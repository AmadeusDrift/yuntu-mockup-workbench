"""Comprehensive regression tests for Image Studio Plan B (crop, resize, rename, acrylic precheck, bottom hooks)."""
import hashlib
import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.request import Request, urlopen

import numpy as np
from PIL import Image, ImageDraw
from psd_tools.constants import BlendMode, Tag

import accessory
import accessory_outline
import accessory_templates
import artwork_adjust
import artwork_adjust_service
import batch_rename
import bottom_hooks
import engine
import image_export
import scene_quality
from cache import cache_key
from server import create_server
from service import Service


def _sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _wait_task(service, timeout=15):
    deadline = time.monotonic() + timeout
    while service.task['status'] in ('running', 'paused', 'stopping') and time.monotonic() < deadline:
        time.sleep(0.01)
    return service.task


class ImageStudioCoreTests(unittest.TestCase):
    def test_black_cutout_removes_exterior_and_keeps_enclosed_black(self):
        img = Image.new('RGBA', (30, 30), (5, 5, 5, 255))
        img.paste((220, 40, 40, 255), (5, 6, 25, 24))
        img.paste((0, 0, 0, 255), (10, 10, 20, 20))
        out, info = artwork_adjust.process_image(img, {'trim': 'black_cutout'})
        with out:
            self.assertEqual(out.size, (20, 18))
            self.assertTrue(info['produced_alpha'])
            # Interior enclosed black stays opaque
            self.assertEqual(out.getpixel((10, 9)), (0, 0, 0, 255))
        # All-black image fails cleanly
        with self.assertRaisesRegex(ValueError, '去黑底'):
            artwork_adjust.process_image(Image.new('RGBA', (16, 16), (0, 0, 0, 255)), {'trim': 'black_cutout'})

    def test_white_threshold_three_levels_change_cutout_sensitivity(self):
        # Outer light-gray halo (232,232,232) around a red square
        img = Image.new('RGBA', (30, 30), (232, 232, 232, 255))
        img.paste((210, 30, 30, 255), (8, 8, 22, 22))
        strict_out, _ = artwork_adjust.process_image(img, {'trim': 'cutout', 'white_threshold': 245})
        wide_out, _ = artwork_adjust.process_image(img, {'trim': 'cutout', 'white_threshold': 225})
        with strict_out, wide_out:
            # Strict (245) leaves 232 border intact (30x30), wide (225) strips it down to ~14x14
            self.assertEqual(strict_out.size, (30, 30))
            self.assertEqual(wide_out.size, (14, 14))

    def test_rotate_flip_and_exif_transpose(self):
        img = Image.new('RGBA', (20, 10), (0, 0, 0, 255))
        img.putpixel((0, 0), (255, 0, 0, 255))
        r90, _ = artwork_adjust.process_image(img, {'trim': 'none', 'rotate': 90})
        with r90:
            self.assertEqual(r90.size, (10, 20))
            self.assertEqual(r90.getpixel((9, 0)), (255, 0, 0, 255))
        r270, _ = artwork_adjust.process_image(img, {'trim': 'none', 'rotate': 270})
        with r270:
            self.assertEqual(r270.size, (10, 20))
            self.assertEqual(r270.getpixel((0, 19)), (255, 0, 0, 255))
        fh, _ = artwork_adjust.process_image(img, {'trim': 'none', 'flip_h': True})
        with fh:
            self.assertEqual(fh.getpixel((19, 0)), (255, 0, 0, 255))
        fv, _ = artwork_adjust.process_image(img, {'trim': 'none', 'flip_v': True})
        with fv:
            self.assertEqual(fv.getpixel((0, 9)), (255, 0, 0, 255))

    def test_rect_crop_aspect_positions_and_per_file_override(self):
        img = Image.new('RGBA', (100, 200), (20, 20, 20, 255))
        img.paste((255, 0, 0, 255), (0, 0, 100, 80))
        img.paste((0, 0, 255, 255), (0, 120, 100, 200))
        top_out, _ = artwork_adjust.process_image(img, {'trim': 'none', 'crop_mode': 'rect', 'crop_aspect': '1:1', 'crop_position': 'top'})
        bot_out, _ = artwork_adjust.process_image(img, {'trim': 'none', 'crop_mode': 'rect', 'crop_aspect': '1:1', 'crop_position': 'bottom'})
        with top_out, bot_out:
            self.assertEqual(top_out.size, (100, 100))
            self.assertEqual(top_out.getpixel((50, 10)), (255, 0, 0, 255))
            self.assertEqual(bot_out.getpixel((50, 90)), (0, 0, 255, 255))
        ov_settings = {
            'trim': 'none', 'crop_mode': 'rect',
            'crop_overrides': {'hero.png': {'x': 0.2, 'y': 0.1, 'w': 0.5, 'h': 0.4}},
        }
        ov_out, info = artwork_adjust.process_image(img, ov_settings, source_key='C:/art/hero.png')
        with ov_out:
            self.assertEqual(ov_out.size, (50, 80))
            self.assertAlmostEqual(info['applied_rect']['w'], 0.5, places=2)

    def test_circle_crop_antialiased_mask_and_smart_auto_framing(self):
        # Tall portrait-like canvas with colorful subject concentrated in upper third
        img = Image.new('RGBA', (120, 260), (245, 245, 245, 255))
        draw = ImageDraw.Draw(img)
        draw.ellipse((25, 18, 95, 88), fill=(220, 45, 45, 255), outline=(30, 30, 180, 255), width=4)
        out, info = artwork_adjust.process_image(img, {'trim': 'none', 'crop_mode': 'circle', 'crop_position': 'auto'})
        with out:
            self.assertEqual(out.size, (120, 120))
            self.assertEqual(out.getpixel((0, 0))[3], 0)
            self.assertEqual(out.getpixel((60, 60))[3], 255)
            # Auto framing should shift circle center upward (cy < 0.45) to capture subject
            self.assertLess(info['auto_circle']['cy'], 0.45)
        # Per-file override shifts to bottom
        ov, ov_info = artwork_adjust.process_image(
            img,
            {'trim': 'none', 'crop_mode': 'circle', 'crop_overrides': {'p.png': {'cx': 0.5, 'cy': 0.8, 'r': 0.8}}},
            source_key='p.png',
        )
        with ov:
            self.assertEqual(ov.size, (96, 96))
            self.assertGreater(ov_info['auto_circle']['cy'], 0.7)

    def test_triptych_and_squares_splits(self):
        wide = Image.new('RGBA', (301, 100), 'white')
        wide.paste('red', (0, 0, 100, 100))
        wide.paste('green', (100, 0, 200, 100))
        wide.paste('blue', (200, 0, 301, 100))
        panels, info = artwork_adjust.process_image_outputs(wide, {'trim': 'none', 'crop_mode': 'triptych'})
        try:
            self.assertEqual(len(panels), 3)
            self.assertEqual(info['split_count'], 3)
            self.assertEqual(info['split_mode'], 'triptych')
            self.assertTrue(all(p.size == (100, 100) for p in panels))
            self.assertEqual(panels[0].getpixel((50, 50)), (255, 0, 0, 255))
            self.assertEqual(panels[1].getpixel((50, 50)), (0, 128, 0, 255))
            self.assertEqual(panels[2].getpixel((50, 50)), (0, 0, 255, 255))
        finally:
            for p in panels:
                p.close()

        # Squares: 250x100 -> 3 overlapping 100x100 squares ([0..100], [100..200], [150..250])
        strip = Image.new('RGBA', (250, 100), 'white')
        strip.paste('red', (0, 0, 100, 100))
        strip.paste('blue', (200, 0, 250, 100))
        tiles, sq_info = artwork_adjust.process_image_outputs(strip, {'trim': 'none', 'crop_mode': 'squares'})
        try:
            self.assertEqual(len(tiles), 3)
            self.assertEqual(sq_info['split_mode'], 'squares')
            self.assertTrue(all(t.size == (100, 100) for t in tiles))
            self.assertEqual(tiles[0].getpixel((10, 50)), (255, 0, 0, 255))
            self.assertEqual(tiles[2].getpixel((90, 50)), (0, 0, 255, 255))
        finally:
            for t in tiles:
                t.close()

    def test_longest_artwork_scale_pixel_limits_and_webp_size_cap(self):
        img = Image.new('RGBA', (400, 200), (40, 120, 220, 255))
        out_long, _ = artwork_adjust.process_image(img, {'trim': 'none', 'size_mode': 'longest', 'longest': 100})
        with out_long:
            self.assertEqual(out_long.size, (100, 50))

        out_scale, _ = artwork_adjust.process_image(img, {'trim': 'none', 'size_mode': 'artwork_scale', 'artwork_scale': 50})
        with out_scale:
            self.assertEqual(out_scale.size, (400, 200))
            self.assertEqual(out_scale.getpixel((0, 0))[3], 0)
            self.assertEqual(out_scale.getpixel((200, 100)), (40, 120, 220, 255))

        # New 20,000 px / 100M pixel limit accepts 10000x5000, rejects 20001 and >100M
        checked = artwork_adjust.settings_checked({'size_mode': 'box', 'width': 10000, 'height': 5000})
        self.assertEqual((checked['width'], checked['height']), (10000, 5000))
        with self.assertRaises(ValueError):
            artwork_adjust.settings_checked({'size_mode': 'box', 'width': 20001, 'height': 100})
        with self.assertRaises(ValueError):
            artwork_adjust.settings_checked({'size_mode': 'box', 'width': 12000, 'height': 10000})

        # WebP & JPG binary-search file size cap on noisy image
        rng = np.random.default_rng(42)
        noisy = Image.fromarray(rng.integers(0, 255, (512, 512, 3), dtype=np.uint8), mode='RGB')
        for fmt in ('jpg', 'webp'):
            full_bytes, _, _ = image_export.encode_image_bytes(noisy, fmt, quality=95, ppi=300, max_file_size_kb=0)
            target_kb = max(12, len(full_bytes) // 2048)
            capped, eff_q, exceeded = image_export.encode_image_bytes(noisy, fmt, quality=95, ppi=300, max_file_size_kb=target_kb)
            self.assertLessEqual(len(capped), target_kb * 1024, f'{fmt} should fit size cap')
            self.assertLess(eff_q, 95)
            self.assertFalse(exceeded)
            # Impossibly tight 1 KB cap reports size_limit_exceeded=True rather than silently failing
            _, floor_q, hit_floor = image_export.encode_image_bytes(noisy, fmt, quality=95, ppi=300, max_file_size_kb=1)
            self.assertEqual(floor_q, 1)
            self.assertTrue(hit_floor)

        # format='keep' switches JPG to PNG when transparency is introduced
        fmt_resolved, fb = artwork_adjust.resolve_output_format({'format': 'keep', 'enable_resize': True}, 'a.jpg', produced_alpha=True)
        self.assertEqual((fmt_resolved, fb), ('png', True))


class BatchRenameAndServiceTests(unittest.TestCase):
    def test_rename_sequence_replace_case_reserved_and_conflicts(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            files = [root / 'a_副本.png', root / 'b_副本.png', root / 'CON.png']
            for f in files:
                Image.new('RGBA', (10, 10), 'red').save(f)

            # Sequence mode HUWE-ZQ-JIT-00001
            s_seq = artwork_adjust.settings_checked({
                'enable_crop': False, 'enable_resize': False, 'enable_rename': True, 'format': 'keep',
                'output_layout': 'flat',
                'rename': {'mode': 'sequence', 'sequence_start': 'HUWE-ZQ-JIT-00001', 'prefix': 'PRE_', 'suffix': '_END', 'case_mode': 'upper'},
            })
            plan = batch_rename.plan_batch_rename(files, root, s_seq)
            self.assertTrue(plan['is_lossless_copy'])
            self.assertEqual([it['outputs'][0] for it in plan['items']], [
                'PRE_HUWE-ZQ-JIT-00001_END.png',
                'PRE_HUWE-ZQ-JIT-00002_END.png',
                'PRE_HUWE-ZQ-JIT-00003_END.png',
            ])

            # Replace rules (delete _副本 + replace) + Windows reserved name guard
            s_rep = artwork_adjust.settings_checked({
                'enable_crop': False, 'enable_resize': False, 'enable_rename': True, 'format': 'keep',
                'output_layout': 'flat',
                'rename': {'mode': 'keep', 'replace_rules': '_副本\na=>alpha', 'case_mode': 'lower'},
            })
            plan2 = batch_rename.plan_batch_rename(files, root, s_rep)
            self.assertEqual([it['outputs'][0] for it in plan2['items']], ['alpha.png', 'b.png', 'con_file.png'])

            # Strict collision error vs auto dedupe
            dup_files = [root / 'x1.png', root / 'x2.png']
            for f in dup_files:
                Image.new('RGBA', (10, 10), 'blue').save(f)
            s_dup_err = artwork_adjust.settings_checked({
                'enable_crop': False, 'enable_resize': False, 'enable_rename': True, 'format': 'keep',
                'output_layout': 'flat',
                'rename': {'mode': 'template', 'template': 'same_name', 'conflict_policy': 'error'},
            })
            with self.assertRaisesRegex(ValueError, '重名冲突'):
                batch_rename.plan_batch_rename(dup_files, root, s_dup_err, strict_raise=True)
            s_dup_auto = artwork_adjust.settings_checked({
                'enable_crop': False, 'enable_resize': False, 'enable_rename': True, 'format': 'keep',
                'output_layout': 'flat',
                'rename': {'mode': 'template', 'template': 'same_name', 'conflict_policy': 'dedupe'},
            })
            plan3 = batch_rename.plan_batch_rename(dup_files, root, s_dup_auto, strict_raise=True)
            self.assertEqual([it['outputs'][0] for it in plan3['items']], ['same_name.png', 'same_name_2.png'])

            # Triptych split generates -01/-02/-03 with zero collisions
            s_trip = artwork_adjust.settings_checked({
                'enable_crop': True, 'crop_mode': 'triptych', 'enable_resize': False, 'enable_rename': True,
                'output_layout': 'flat',
                'rename': {'mode': 'sequence', 'sequence_start': 'TRIP-01'},
            })
            plan_trip = batch_rename.plan_batch_rename(dup_files, root, s_trip, strict_raise=True)
            self.assertEqual(plan_trip['total_outputs'], 6)
            self.assertEqual(plan_trip['items'][0]['outputs'], ['TRIP-01-01.png', 'TRIP-01-02.png', 'TRIP-01-03.png'])
            self.assertEqual(plan_trip['items'][1]['outputs'], ['TRIP-02-01.png', 'TRIP-02-02.png', 'TRIP-02-03.png'])

    def test_lossless_rename_only_batch_preserves_exact_bytes_without_pixel_decode(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src = root / 'in'
            sub = src / 'groupA'
            sub.mkdir(parents=True)
            out = root / 'out'
            img1 = src / '01_photo.jpg'
            img2 = sub / '02_photo.png'
            Image.new('RGB', (40, 30), (120, 80, 200)).save(img1, format='JPEG', quality=88)
            Image.new('RGBA', (25, 25), (10, 200, 90, 180)).save(img2, format='PNG')
            sha1, sha2 = _sha256(img1), _sha256(img2)

            app = Service(root / 'data')
            settings = {
                'enable_crop': False, 'enable_resize': False, 'enable_rename': True,
                'format': 'keep', 'output_layout': 'flat',
                'rename': {'mode': 'sequence', 'sequence_start': 'SKU-0001'},
            }
            with patch.object(artwork_adjust, 'process_file_outputs', side_effect=AssertionError('must not decode pixels')):
                artwork_adjust_service.batch(app, src, out, settings)
                task = _wait_task(app)
            self.assertEqual(task['status'], 'done', task.get('error'))
            dest = Path(task['results'][0])
            self.assertTrue(dest.name.startswith('图片处理_'))
            out1 = dest / 'SKU-0001.jpg'
            out2 = dest / 'SKU-0002.png'
            self.assertTrue(out1.is_file() and out2.is_file())
            self.assertEqual(_sha256(out1), sha1)
            self.assertEqual(_sha256(out2), sha2)
            app.close()

    def test_preserve_tree_nested_output_exclusion_and_resume(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src = root / 'in'
            (src / 'cat1').mkdir(parents=True)
            (src / 'cat2').mkdir(parents=True)
            for p in (src / 'cat1' / 'a.png', src / 'cat2' / 'b.png'):
                Image.new('RGBA', (20, 10), 'red').save(p)
            app = Service(root / 'data')
            nested_out = src / '图片处理_nested'
            # Nested output is allowed when allow_nested_output=True and auto-excluded on scan
            settings = {
                'enable_crop': False, 'enable_resize': True, 'size_mode': 'longest', 'longest': 10,
                'format': 'png', 'output_layout': 'preserve_tree', 'allow_nested_output': True, 'workers': 1,
            }
            artwork_adjust_service.batch(app, src, nested_out, settings)
            task = _wait_task(app)
            self.assertEqual(task['status'], 'done', task.get('error'))
            dest = Path(task['results'][0])
            self.assertTrue((dest / 'cat1' / 'a.png').is_file())
            self.assertTrue((dest / 'cat2' / 'b.png').is_file())
            with Image.open(dest / 'cat1' / 'a.png') as im:
                self.assertEqual(im.size, (10, 5))
            # Running a second time with nested_out already populated excludes nested_out images!
            prev_preview = artwork_adjust_service.rename_preview(app, {
                'input': str(src), 'output': str(nested_out), 'settings': settings,
            })
            self.assertEqual(prev_preview['total_inputs'], 2)
            # Resume skips intact files
            stamp = (dest / 'cat1' / 'a.png').stat().st_mtime_ns
            artwork_adjust_service.resume(app, str(dest))
            task2 = _wait_task(app)
            self.assertEqual(task2['status'], 'done', task2.get('error'))
            self.assertEqual((dest / 'cat1' / 'a.png').stat().st_mtime_ns, stamp)
            app.close()

    def test_http_rename_preview_and_template_slots_endpoints(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src = root / 'art'
            src.mkdir()
            Image.new('RGBA', (100, 50), 'green').save(src / 'item_副本.png')
            Image.new('RGBA', (100, 50), 'blue').save(src / 'other.png')

            app = Service(root / 'state')
            # Seed a mock template + cached template.json with smart-object slot size
            tpl = {
                'id': 'tpl1', 'name': '圆牌母版', 'path': str(root / 'mock.psd'),
                'digest': 'abc123', 'canvas': [2000, 2000],
                'scenes': [{'id': '0', 'name': '主图', 'mode': 'replace', 'targets': ['0.1']}],
            }
            app.templates = [tpl]
            cache_dir = app.cache.root / cache_key(tpl)
            cache_dir.mkdir(parents=True, exist_ok=True)
            (cache_dir / 'template.json').write_text(json.dumps({
                'version': 5, 'scenes': [{'name': '主图', 'fixed': False, 'ops': [{'kind': 'slot', 'native_size': [1600, 1200]}]}],
            }), encoding='utf-8')

            server = create_server(app)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            base = f'http://127.0.0.1:{server.server_port}'
            try:
                with urlopen(f'{base}/api/adjust/template-slots', timeout=5) as resp:
                    slots_res = json.load(resp)
                self.assertEqual(len(slots_res['slots']), 1)
                self.assertEqual((slots_res['slots'][0]['width'], slots_res['slots'][0]['height']), (1600, 1200))
                self.assertEqual(slots_res['slots'][0]['source'], 'slot')

                payload = json.dumps({
                    'input': str(src),
                    'query': 'item',
                    'settings': {
                        'enable_crop': False, 'enable_resize': False, 'enable_rename': True,
                        'format': 'keep', 'output_layout': 'flat',
                        'rename': {'mode': 'keep', 'replace_rules': '_副本', 'prefix': 'OK_'},
                    },
                }).encode('utf-8')
                req = Request(f'{base}/api/adjust/rename-preview', payload, {'Content-Type': 'application/json', 'X-Workbench': '1'})
                with urlopen(req, timeout=5) as resp:
                    rp = json.load(resp)
                self.assertEqual(rp['total_inputs'], 2)
                self.assertEqual(rp['matched'], 1)
                self.assertTrue(rp['is_lossless_copy'])
                self.assertEqual(rp['items'][0]['outputs'], ['OK_item.png'])
            finally:
                server.shutdown()
                server.server_close()
                thread.join(5)
                app.close()


class PlanBPodFeaturesTests(unittest.TestCase):
    def test_acrylic_precheck_detects_opaque_edge_touch_and_isolated_specks(self):
        # 1. Clean transparent centered shape -> ok=True
        clean = Image.new('RGBA', (120, 120), (0, 0, 0, 0))
        ImageDraw.Draw(clean).ellipse((25, 25, 95, 95), fill=(200, 50, 50, 255))
        res_clean = accessory_outline.inspect_acrylic_artwork(clean)
        self.assertTrue(res_clean['ok'])
        self.assertEqual(res_clean['warnings'], [])

        # 2. Opaque image -> code 'opaque'
        opaque = Image.new('RGBA', (100, 100), (255, 255, 255, 255))
        res_opaque = accessory_outline.inspect_acrylic_artwork(opaque)
        self.assertFalse(res_opaque['ok'])
        self.assertIn('opaque', [w['code'] for w in res_opaque['warnings']])

        # 3. Edge-touching + tiny isolated speck -> codes 'edge_touch' and 'isolated_specks'
        dirty = Image.new('RGBA', (120, 120), (0, 0, 0, 0))
        dirty.paste((40, 140, 220, 255), (0, 20, 80, 100))  # touches left edge
        dirty.paste((255, 0, 0, 255), (105, 10, 108, 13))   # tiny 3x3 stray island
        res_dirty = accessory_outline.inspect_acrylic_artwork(dirty)
        codes = [w['code'] for w in res_dirty['warnings']]
        self.assertIn('edge_touch', codes)
        self.assertIn('isolated_specks', codes)
        self.assertEqual(res_dirty['island_count'], 1)

    def test_bottom_hook_recognition_calibration_translation_and_top_clamping(self):
        self.assertTrue(bottom_hooks.is_hook_layer_name('底部挂钩'))
        self.assertTrue(bottom_hooks.is_hook_layer_name('Bottom Hook'))
        self.assertFalse(bottom_hooks.is_hook_layer_name('webhook_icon'))

        # Original product: 100x100 opaque rect at (50, 40) -> bottom at y=140
        orig_prod = Image.new('RGBA', (100, 100), (200, 60, 60, 255))
        # Hook: 20x40 at (90, 132) -> center x=100 (x_fraction=0.5), top=132 -> overlap=8 px
        hook_bmp = Image.new('RGBA', (20, 40), (0, 0, 0, 0))
        ImageDraw.Draw(hook_bmp).rectangle((6, 0, 13, 39), fill=(180, 180, 190, 255))

        cal = bottom_hooks.calibrate_bottom_hook(hook_bmp, (90, 132), orig_prod, (50, 40))
        self.assertIsNotNone(cal)
        self.assertAlmostEqual(cal['x_fraction'], 0.5, delta=0.05)
        self.assertAlmostEqual(cal['overlap'], 8.0, delta=1.0)

        # Compile binding with mock PSD sibling layers
        quad = [50, 40, 150, 40, 150, 140, 50, 140]
        data = {b'Sz  ': {b'Wdth': 100, b'Hght': 100}, b'Trnf': quad}
        blocks = type('Blocks', (dict,), {'get_data': dict.get})
        product = SimpleNamespace(
            name='PRODUCT', visible=True, kind='smartobject', clipping=False, left=50, top=40,
            tagged_blocks=blocks({Tag.SMART_OBJECT_LAYER_DATA1: SimpleNamespace(data=data)}),
            topil=lambda: orig_prod.copy(),
        )
        hook_layer = SimpleNamespace(
            name='底部挂钩', visible=True, kind='pixel', clipping=False, opacity=255,
            blend_mode=BlendMode.NORMAL, fill_opacity=255, has_vector_mask=lambda: False,
            has_effects=lambda: False, topil=lambda: hook_bmp.copy(),
            width=20, height=40, left=90, top=132,
        )
        assets = {}

        def add_asset(im):
            k = f'a{len(assets)}'
            assets[k] = im
            return k

        compiler = SimpleNamespace(target_layer_ids={id(product)}, mask=lambda *a, **kw: None, asset=add_asset)
        bindings = bottom_hooks.hook_bindings([product, hook_layer], compiler)
        self.assertIn(id(hook_layer), bindings)
        op, fixed = bottom_hooks.compile_bottom_hook(compiler, hook_layer, (200, 220), '挂钩', bindings[id(hook_layer)], with_original=True)
        self.assertEqual(op['kind'], 'bottom_hook')
        self.assertIsNotNone(fixed)

        # Capabilities & depends_on_artwork report hook=True
        scene = {'name': '挂钩场景', 'width': 200, 'height': 220, 'ops': [
            op, {'kind': 'slot', 'native_size': [100, 100], 'quad': [[50, 40], [150, 40], [150, 140], [50, 140]]}
        ]}
        caps = accessory_templates.scene_capabilities(scene)
        self.assertTrue(caps['hook'])
        self.assertTrue(scene_quality.depends_on_artwork(op))

        # Render with match_hanging=False -> unchanged original position (90, 132)
        renderer = SimpleNamespace(assets=assets, allow_placement_overflow=False)
        unmatched = bottom_hooks.render_bottom_hook(renderer, op, (200, 220), None, {'match_hook': False}, {}, {})
        self.assertEqual(unmatched.getbbox()[1], 132)

        # Render with shorter artwork (height only 50 in top half of 100x100) -> hook shifts UP by ~50 px, pure translation!
        short_art = Image.new('RGBA', (100, 100), (0, 0, 0, 0))
        short_art.paste((30, 180, 70, 255), (10, 0, 90, 50))
        opts = {'fit': 'contain', 'fit_policy': 2, 'match_hanging': True}
        prepared = {}
        art_out, ctx = accessory.prepare_scene_artwork(scene, short_art, opts, prepared)
        self.assertTrue(ctx['match_hook'])
        matched = bottom_hooks.render_bottom_hook(renderer, op, (200, 220), art_out, ctx, opts, prepared)
        bbox = matched.getbbox()
        self.assertIsNotNone(bbox)
        # Pure translation keeps hook exact size (8x40 solid bbox)
        self.assertEqual((bbox[2] - bbox[0], bbox[3] - bbox[1]), (8, 40))
        # New artwork bottom is at 40 + 50 = 90 (with contain centered in 100x100 -> y=40..90? wait: short_art is 100x100 transparent bottom)
        # short_art occupies rows 0..50 inside 100x100 -> scene y = 40..90 -> hook top ~ 90 - 8 = 82 (much higher than 132!)
        self.assertLess(bbox[1], 95)
        self.assertGreater(bbox[1], 70)

        # Top-breakthrough clamping on paper-thin artwork (height 4 px, overlap=8 px):
        # Hook top must stay >= target_top_y + 2 (never poke above artwork top!)
        nx, ny = bottom_hooks.compute_hook_position(100.0, 54.0, 50.0, cal)
        self.assertGreaterEqual(ny + cal['hook_top_local'], 52.0)

        # scale_accessory scales calibration cleanly
        op_scaled = json.loads(json.dumps(op))
        accessory_templates.scale_accessory(op_scaled, 0.5)
        self.assertAlmostEqual(op_scaled['calibration']['x_fraction'], cal['x_fraction'], places=5)
        self.assertAlmostEqual(op_scaled['calibration']['overlap'], cal['overlap'] * 0.5, places=3)


class P1AuditRegressionTests(unittest.TestCase):
    """Targeted regression tests for all 4 P1 defects found in independent audit."""

    def test_p1_1_keep_format_alpha_collision_and_artwork_scale_no_overwrite(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src = root / 'in'
            src.mkdir()
            Image.new('RGB', (100, 200), (220, 40, 40)).save(src / 'hero.jpg', format='JPEG')
            Image.new('RGBA', (100, 200), (40, 80, 220, 255)).save(src / 'hero.png', format='PNG')
            app = Service(root / 'data')
            try:
                for mode_cfg in (
                    {'size_mode': 'box', 'width': 100, 'height': 100, 'fit': 'contain'},
                    {'size_mode': 'artwork_scale', 'artwork_scale': 60},
                ):
                    with self.subTest(mode_cfg=mode_cfg):
                        # Strict mode rejects before creating files
                        s_err = {
                            'enable_crop': False, 'enable_resize': True, 'enable_rename': True,
                            'format': 'keep', 'output_layout': 'flat',
                            'rename': {'mode': 'keep', 'conflict_policy': 'error'},
                            **mode_cfg,
                        }
                        rp = artwork_adjust_service.rename_preview(app, {'input': str(src), 'settings': s_err})
                        self.assertEqual(rp['conflict_count'], 1, rp)
                        with self.assertRaisesRegex(ValueError, '重名冲突'):
                            artwork_adjust_service.batch(app, src, root / 'out_err', s_err)

                        # Dedupe mode writes 2 distinct non-overlapping PNGs
                        s_dedupe = dict(s_err, rename={'mode': 'keep', 'conflict_policy': 'dedupe'})
                        artwork_adjust_service.batch(app, src, root / 'out_ok', s_dedupe)
                        task = _wait_task(app)
                        self.assertEqual(task['status'], 'done', task.get('error'))
                        dest = Path(task['results'][0])
                        pngs = sorted(p.name for p in dest.glob('*.png'))
                        self.assertEqual(pngs, ['hero.png', 'hero_2.png'])
                        self.assertNotEqual(_sha256(dest / 'hero.png'), _sha256(dest / 'hero_2.png'))
            finally:
                app.close()

    def test_p1_1_trimmed_squares_collision_with_existing_suffixed_name(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src = root / 'in'
            src.mkdir()
            # sku.png is 200x200 canvas with opaque 200x80 strip -> after transparent trim becomes 200x80 -> 3 squares
            im1 = Image.new('RGBA', (200, 200), (0, 0, 0, 0))
            im1.paste((210, 40, 40, 255), (0, 60, 200, 140))
            im1.save(src / 'sku.png')
            # sku-01.png is opaque 100x100 -> 1 square named sku-01.png (collides with sku.png's first square!)
            Image.new('RGBA', (100, 100), (40, 180, 70, 255)).save(src / 'sku-01.png')

            app = Service(root / 'data')
            try:
                settings = {
                    'enable_crop': True, 'trim': 'transparent', 'crop_mode': 'squares',
                    'enable_resize': False, 'enable_rename': True, 'output_layout': 'flat',
                    'rename': {'mode': 'keep', 'conflict_policy': 'dedupe'},
                }
                rp = artwork_adjust_service.rename_preview(app, {'input': str(src), 'settings': settings})
                self.assertEqual(rp['total_outputs'], 4)
                self.assertEqual(rp['dedupe_count'], 1)
                artwork_adjust_service.batch(app, src, root / 'out', settings)
                task = _wait_task(app)
                self.assertEqual(task['status'], 'done', task.get('error'))
                dest = Path(task['results'][0])
                files = sorted(p.name for p in dest.glob('*.png'))
                self.assertEqual(len(files), 4, files)
                self.assertEqual(len(set(files)), 4)
            finally:
                app.close()

    def test_p1_1_template_width_height_reflects_circle_and_triptych_final_size(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src = root / 'in'
            src.mkdir()
            Image.new('RGBA', (300, 100), (40, 120, 220, 255)).save(src / 'wide.png')
            app = Service(root / 'data')
            try:
                for crop_mode, expected in (
                    ('circle', ['wide_100x100.png']),
                    ('triptych', ['wide_100x100-01.png', 'wide_100x100-02.png', 'wide_100x100-03.png']),
                ):
                    with self.subTest(crop_mode=crop_mode):
                        settings = {
                            'enable_crop': True, 'trim': 'none', 'crop_mode': crop_mode,
                            'enable_resize': False, 'enable_rename': True, 'output_layout': 'flat',
                            'rename': {'mode': 'template', 'template': '{name}_{width}x{height}'},
                        }
                        rp = artwork_adjust_service.rename_preview(app, {'input': str(src), 'settings': settings})
                        self.assertEqual(rp['items'][0]['outputs'], expected)
                        artwork_adjust_service.batch(app, src, root / f'out_{crop_mode}', settings)
                        task = _wait_task(app)
                        self.assertEqual(task['status'], 'done', task.get('error'))
                        dest = Path(task['results'][0])
                        self.assertEqual(sorted(p.name for p in dest.glob('*.png')), expected)
            finally:
                app.close()

    def test_p1_1_lossless_copy_preserves_bmp_tif_tiff_ext_and_reserved_stem_aux_dot(self):
        clean_aux, warns = batch_rename.sanitize_stem('AUX.test')
        self.assertEqual(clean_aux, 'AUX_file.test')
        self.assertTrue(warns)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src = root / 'in'
            src.mkdir()
            bmp = src / '01_a.bmp'
            tif = src / '02_b.tif'
            tiff = src / '03_c.tiff'
            Image.new('RGB', (20, 20), (200, 10, 10)).save(bmp, format='BMP')
            Image.new('RGB', (20, 20), (10, 200, 10)).save(tif, format='TIFF')
            Image.new('RGB', (20, 20), (10, 10, 200)).save(tiff, format='TIFF')
            shas = [_sha256(bmp), _sha256(tif), _sha256(tiff)]

            app = Service(root / 'data')
            try:
                settings = {
                    'enable_crop': False, 'enable_resize': False, 'enable_rename': True,
                    'format': 'keep', 'output_layout': 'flat',
                    'rename': {'mode': 'sequence', 'sequence_start': 'RAW-01'},
                }
                artwork_adjust_service.batch(app, src, root / 'out', settings)
                task = _wait_task(app)
                self.assertEqual(task['status'], 'done', task.get('error'))
                dest = Path(task['results'][0])
                expected = [dest / 'RAW-01.bmp', dest / 'RAW-02.tif', dest / 'RAW-03.tiff']
                for out_p, orig_sha in zip(expected, shas):
                    self.assertTrue(out_p.is_file(), f'Missing {out_p}')
                    self.assertEqual(_sha256(out_p), orig_sha)
            finally:
                app.close()

    def test_p1_2_batch_output_has_no_state_json_and_discoverable_for_mockup_and_resumable(self):
        from artwork_sources import discover
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src = root / 'in'
            src.mkdir()
            Image.new('RGBA', (40, 40), (200, 50, 50, 255)).save(src / 'a.png')
            Image.new('RGBA', (40, 40), (50, 50, 200, 255)).save(src / 'b.png')
            app = Service(root / 'data')
            try:
                settings = {
                    'enable_crop': False, 'enable_resize': True, 'size_mode': 'longest', 'longest': 20,
                    'format': 'png', 'output_layout': 'flat',
                }
                artwork_adjust_service.batch(app, src, root / 'out', settings)
                task = _wait_task(app)
                self.assertEqual(task['status'], 'done', task.get('error'))
                dest = Path(task['results'][0])
                # Output folder must NOT contain 运行状态.json so mockup workbench discovers all images!
                self.assertFalse((dest / '运行状态.json').exists())
                discovered = discover(dest)
                self.assertEqual(sorted(p.name for p in discovered), ['a.png', 'b.png'])
                # Resume still works via separated metadata directory under app.root / adjust-batches
                stamp = (dest / 'a.png').stat().st_mtime_ns
                artwork_adjust_service.resume(app, str(dest))
                task2 = _wait_task(app)
                self.assertEqual(task2['status'], 'done', task2.get('error'))
                self.assertEqual((dest / 'a.png').stat().st_mtime_ns, stamp)
            finally:
                app.close()

    def test_p1_2_legacy_folder_new_batch_externalizes_metadata_and_keeps_old_resume_compat(self):
        from artwork_sources import discover
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src = root / 'in'
            src.mkdir()
            Image.new('RGBA', (40, 40), (200, 50, 50, 255)).save(src / 'a.png')
            Image.new('RGBA', (40, 40), (50, 50, 200, 255)).save(src / 'b.png')
            app = Service(root / 'data')
            try:
                # 1. New batch in legacy_folder (每图独立子目录) mode: crop + resize enabled, rename disabled, PNG
                settings = {
                    'enable_crop': True, 'trim': 'transparent',
                    'enable_resize': True, 'size_mode': 'width', 'width': 20,
                    'enable_rename': False, 'format': 'png', 'output_layout': 'legacy_folder',
                }
                artwork_adjust_service.batch(app, src, root / 'out_new', settings)
                task = _wait_task(app)
                self.assertEqual(task['status'], 'done', task.get('error'))
                dest = Path(task['results'][0])
                self.assertTrue((dest / 'a' / 'a.png').is_file())
                self.assertTrue((dest / 'b' / 'b.png').is_file())
                # No metadata files in user output root -> discover() finds 2/2 images!
                self.assertFalse((dest / '运行状态.json').exists())
                self.assertFalse((dest / '批次运行锁').exists())
                self.assertFalse((dest / '处理记录.csv').exists())
                discovered = discover(dest)
                self.assertEqual(sorted(p.name for p in discovered), ['a.png', 'b.png'])
                # Separated metadata exists in app.root/adjust-batches and supports resume
                entry = app.history[0]
                self.assertTrue(entry.get('meta_dir'))
                self.assertTrue((Path(entry['meta_dir']) / '运行状态.json').is_file())
                stamp_a = (dest / 'a' / 'a.png').stat().st_mtime_ns
                artwork_adjust_service.resume(app, str(dest))
                task_resumed = _wait_task(app)
                self.assertEqual(task_resumed['status'], 'done', task_resumed.get('error'))
                self.assertEqual((dest / 'a' / 'a.png').stat().st_mtime_ns, stamp_a)

                # 2. Old legacy batch whose 运行状态.json already lives in dest remains resumable
                manifest = artwork_adjust.ensure_manifest(app.root)
                old_dest, old_state = artwork_adjust.batch(manifest, src, root / 'out_old', settings, workers=1)
                self.assertTrue((old_dest / '运行状态.json').is_file())
                self.assertEqual(old_state['status'], '已完成')
                app.history.append({
                    'path': str(old_dest), 'name': '印花调整', 'kind': 'adjust_batch',
                    'template_ids': [], 'template_names': [], 'status': '已完成',
                    'created_at': '2026-01-01 00:00:00', 'settings': artwork_adjust.settings_checked(settings),
                    'input': str(src), 'output': str(root / 'out_old'),
                    'counts': {'success': 2, 'failed': 0},
                })
                old_stamp = (old_dest / 'a' / 'a.png').stat().st_mtime_ns
                artwork_adjust_service.resume(app, str(old_dest))
                task_old_resume = _wait_task(app)
                self.assertEqual(task_old_resume['status'], 'done', task_old_resume.get('error'))
                self.assertEqual((old_dest / 'a' / 'a.png').stat().st_mtime_ns, old_stamp)
            finally:
                app.close()

    def test_p1_3_bottom_hook_with_local_pixel_mask_remains_visible_after_upward_shift(self):
        # Original product 100x100 at (50, 40) -> bottom at y=140
        orig_prod = Image.new('RGBA', (100, 100), (200, 60, 60, 255))
        hook_bmp = Image.new('RGBA', (20, 40), (0, 0, 0, 0))
        ImageDraw.Draw(hook_bmp).rectangle((6, 0, 13, 39), fill=(180, 180, 190, 255))
        # Local pixel mask: white ONLY around original hook position (90, 132, 110, 172) on 200x220 canvas
        local_mask = Image.new('L', (200, 220), 0)
        ImageDraw.Draw(local_mask).rectangle((90, 132, 110, 172), fill=255)

        quad = [50, 40, 150, 40, 150, 140, 50, 140]
        data = {b'Sz  ': {b'Wdth': 100, b'Hght': 100}, b'Trnf': quad}
        blocks = type('Blocks', (dict,), {'get_data': dict.get})
        product = SimpleNamespace(
            name='PRODUCT', visible=True, kind='smartobject', clipping=False, left=50, top=40,
            tagged_blocks=blocks({Tag.SMART_OBJECT_LAYER_DATA1: SimpleNamespace(data=data)}),
            topil=lambda: orig_prod.copy(),
        )
        hook_layer = SimpleNamespace(
            name='挂钩', visible=True, kind='pixel', clipping=False, opacity=255,
            blend_mode=BlendMode.NORMAL, fill_opacity=255, has_vector_mask=lambda: False,
            has_effects=lambda: False, topil=lambda: hook_bmp.copy(),
            width=20, height=40, left=90, top=132,
            mask=SimpleNamespace(bbox=(90, 132, 110, 172)),
        )
        assets = {}

        def add_asset(im):
            k = f'a{len(assets)}'
            assets[k] = im
            return k

        compiler = SimpleNamespace(
            target_layer_ids={id(product)},
            mask=lambda item, *a, **kw: local_mask if item is hook_layer else None,
            asset=add_asset,
        )
        bindings = bottom_hooks.hook_bindings([product, hook_layer], compiler)
        op, _ = bottom_hooks.compile_bottom_hook(
            compiler, hook_layer, (200, 220), '挂钩', bindings[id(hook_layer)], with_original=True
        )
        self.assertEqual(op.get('hook_mask_mode'), 'local')

        # Short artwork shifts hook upward by ~50px
        short_art = Image.new('RGBA', (100, 100), (0, 0, 0, 0))
        short_art.paste((30, 180, 70, 255), (10, 0, 90, 50))
        scene = {'name': '挂钩', 'width': 200, 'height': 220, 'ops': [
            op, {'kind': 'slot', 'native_size': [100, 100], 'quad': [[50, 40], [150, 40], [150, 140], [50, 140]]}
        ]}
        opts = {'fit': 'contain', 'fit_policy': 2, 'match_hanging': True}
        prepared = {}
        art_out, ctx = accessory.prepare_scene_artwork(scene, short_art, opts, prepared)
        renderer = SimpleNamespace(assets=assets, allow_placement_overflow=False)

        # Full-size render: hook must remain completely visible (8x40) at shifted position
        rendered_full = bottom_hooks.render_bottom_hook(renderer, op, (200, 220), art_out, ctx, opts, prepared)
        bbox_full = rendered_full.getbbox()
        self.assertIsNotNone(bbox_full, 'Masked hook vanished after upward shift!')
        self.assertEqual((bbox_full[2] - bbox_full[0], bbox_full[3] - bbox_full[1]), (8, 40))
        self.assertLess(bbox_full[1], 95)

        # Scaled thumbnail render (0.5x): hook must also remain visible and non-empty
        op_half = json.loads(json.dumps(op))
        accessory_templates.scale_accessory(op_half, 0.5)
        assets_half = {
            k: v.resize((max(1, round(v.width * 0.5)), max(1, round(v.height * 0.5))), Image.Resampling.LANCZOS)
            for k, v in assets.items()
        }
        renderer_half = SimpleNamespace(assets=assets_half, allow_placement_overflow=False)
        rendered_half = bottom_hooks.render_bottom_hook(renderer_half, op_half, (100, 110), art_out, ctx, opts, {})
        bbox_half = rendered_half.getbbox()
        self.assertIsNotNone(bbox_half, 'Masked hook vanished in scaled thumbnail preview!')
        self.assertGreaterEqual(bbox_half[2] - bbox_half[0], 3)
        self.assertGreaterEqual(bbox_half[3] - bbox_half[1], 18)

    def test_p1_4_rotated_preview_returns_rotated_crop_stage_matching_output_aspect(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src = root / 'wide.png'
            Image.new('RGBA', (240, 120), (40, 120, 220, 255)).save(src)
            app = Service(root / 'data')
            try:
                settings = {
                    'enable_crop': True, 'trim': 'none', 'rotate': 90,
                    'crop_mode': 'rect', 'crop_aspect': '1:1', 'crop_position': 'center',
                    'enable_resize': False,
                }
                artwork_adjust_service.preview(app, src, settings)
                task = _wait_task(app)
                self.assertEqual(task['status'], 'done', task.get('error'))
                prev = task['adjust_preview']
                self.assertEqual(prev['source_size'], [240, 120])
                self.assertEqual(prev['crop_stage_size'], [120, 240])
                self.assertEqual(prev['output_size'], [120, 120])
                rect = prev['applied_rect']
                # Pixel dimensions on crop_stage_size must be exact 120x120 square
                px_w = round(rect['w'] * prev['crop_stage_size'][0])
                px_h = round(rect['h'] * prev['crop_stage_size'][1])
                self.assertEqual((px_w, px_h), (120, 120))
                stage_file = app.root / prev['crop_stage_url'].removeprefix('/media/')
                with Image.open(stage_file) as stage_img:
                    self.assertEqual(stage_img.size, (120, 240))
            finally:
                app.close()


if __name__ == '__main__':
    unittest.main()

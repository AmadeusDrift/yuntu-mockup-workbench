"""Comprehensive v1.5.0 Rust native mockup engine verification suite."""
from concurrent.futures import ThreadPoolExecutor
import copy
import gc
import json
import math
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch
import weakref

import numpy as np
from PIL import Image, ImageDraw, JpegImagePlugin

import blend_modes
import engine
import parallel_batch
import rust_engine
from service import Service

FIXTURE_PSDS = Path(r'C:\Users\12079\htc-rust-perf-lab\fixtures\psds')
FIXTURE_ARTWORKS = Path(r'C:\Users\12079\htc-rust-perf-lab\fixtures\artworks')


def compute_psnr(img_a: Image.Image, img_b: Image.Image) -> float:
    a = np.asarray(img_a.convert('RGBA'), dtype=np.float64)
    b = np.asarray(img_b.convert('RGBA'), dtype=np.float64)
    assert a.shape == b.shape, f'shape mismatch: {a.shape} vs {b.shape}'
    mse = float(np.mean((a - b) ** 2))
    if mse == 0.0:
        return float('inf')
    return 10.0 * math.log10((255.0 ** 2) / mse)


def compute_ssim(img_a: Image.Image, img_b: Image.Image) -> float:
    """Global/windowed luminance-channel SSIM (Wang et al. 2004, 8x8 block average)."""
    a = np.asarray(img_a.convert('RGB'), dtype=np.float64)
    b = np.asarray(img_b.convert('RGB'), dtype=np.float64)
    assert a.shape == b.shape
    # Compute per-channel SSIM over 8x8 non-overlapping blocks (fast, deterministic, no scipy)
    c1 = (0.01 * 255.0) ** 2
    c2 = (0.03 * 255.0) ** 2
    h, w, ch = a.shape
    bh, bw = max(1, h // 8), max(1, w // 8)
    if h >= 8 and w >= 8:
        a_blk = a[:bh * 8, :bw * 8].reshape(bh, 8, bw, 8, ch).transpose(0, 2, 4, 1, 3).reshape(-1, 64)
        b_blk = b[:bh * 8, :bw * 8].reshape(bh, 8, bw, 8, ch).transpose(0, 2, 4, 1, 3).reshape(-1, 64)
    else:
        a_blk = a.reshape(1, -1)
        b_blk = b.reshape(1, -1)
    mu_a = a_blk.mean(axis=1)
    mu_b = b_blk.mean(axis=1)
    da = a_blk - mu_a[:, None]
    db = b_blk - mu_b[:, None]
    var_a = (da * da).mean(axis=1)
    var_b = (db * db).mean(axis=1)
    cov = (da * db).mean(axis=1)
    num = (2.0 * mu_a * mu_b + c1) * (2.0 * cov + c2)
    den = (mu_a * mu_a + mu_b * mu_b + c1) * (var_a + var_b + c2)
    return float(np.mean(num / den))


def make_rich_artwork(size=(160, 120), transparent=False) -> Image.Image:
    w, h = size
    if transparent:
        # Supersample 2x for realistic antialiased transparent edges (like real PNG cutouts)
        sw, sh = w * 2, h * 2
        hi = Image.new('RGBA', (sw, sh), (0, 0, 0, 0))
        draw = ImageDraw.Draw(hi)
        draw.ellipse((sw // 8, sh // 8, sw * 7 // 8, sh * 7 // 8), fill=(215, 55, 70, 255))
        draw.rectangle((sw // 3, sh // 4, sw * 2 // 3, sh * 3 // 4), fill=(35, 145, 220, 190))
        draw.polygon([(sw // 2, sh // 6), (sw * 3 // 4, sh * 4 // 5), (sw // 4, sh * 4 // 5)], fill=(250, 200, 40, 220))
        return hi.resize((w, h), Image.Resampling.LANCZOS)
    im = Image.new('RGBA', (w, h), (245, 240, 232, 255))
    draw = ImageDraw.Draw(im)
    for y in range(h):
        for x in range(0, w, 4):
            r = (x * 255) // max(1, w - 1)
            g = (y * 255) // max(1, h - 1)
            b = ((x + y) * 127) // max(1, w + h - 2)
            draw.rectangle((x, y, x + 3, y), fill=(r, g, b, 255))
    draw.ellipse((w // 5, h // 5, w * 4 // 5, h * 4 // 5), outline=(20, 20, 20, 255), width=3)
    return im


class RustEngineUnitTests(unittest.TestCase):
    def test_dll_available_and_engine_info_contract(self):
        self.assertTrue(rust_engine.is_available(), 'htc_native_core.dll must be loaded')
        self.assertEqual(rust_engine.engine_version(), '1.5.0')
        default_info = rust_engine.engine_info()
        self.assertEqual(default_info, {
            'available': True,
            'active': 'rust',
            'version': '1.5.0',
            'mode': 'auto',
            'performanceMode': 'balanced',
        })
        py_info = rust_engine.engine_info({'engine_mode': 'python', 'performance_mode': 'turbo'})
        self.assertEqual(py_info, {
            'available': True,
            'active': 'python',
            'version': '1.5.0',
            'mode': 'python',
            'performanceMode': 'turbo',
        })

    def test_service_state_and_progress_expose_render_engine(self):
        with tempfile.TemporaryDirectory() as td:
            app = Service(Path(td) / 'data')
            prog = app.progress_state()
            full = app.state()
            for snapshot in (prog, full):
                self.assertIn('renderEngine', snapshot)
                re_info = snapshot['renderEngine']
                self.assertEqual(set(re_info.keys()), {'available', 'active', 'version', 'mode', 'performanceMode'})
                self.assertTrue(re_info['available'])
                self.assertEqual(re_info['active'], 'rust')
                self.assertEqual(re_info['version'], '1.5.0')
                self.assertEqual(re_info['mode'], 'auto')
                self.assertEqual(re_info['performanceMode'], 'balanced')

            app.preferences['settings']['engine_mode'] = 'python'
            app.preferences['settings']['performance_mode'] = 'turbo'
            updated = app.progress_state()['renderEngine']
            self.assertEqual(updated['active'], 'python')
            self.assertEqual(updated['mode'], 'python')
            self.assertEqual(updated['performanceMode'], 'turbo')

    def test_settings_checked_preserves_legacy_keys_and_validates_new_ones(self):
        base = dict(width=0, height=0, ppi=72, quality=85, fit='auto', format='jpg')
        checked = engine.settings_checked(base)
        self.assertNotIn('engine_mode', checked)
        self.assertNotIn('performance_mode', checked)

        for em in ('auto', 'python'):
            for pm in ('balanced', 'turbo'):
                s = engine.settings_checked(dict(base, engine_mode=em, performance_mode=pm))
                self.assertEqual(s['engine_mode'], em)
                self.assertEqual(s['performance_mode'], pm)

        with self.assertRaises(ValueError):
            engine.settings_checked(dict(base, engine_mode='gpu'))
        with self.assertRaises(ValueError):
            engine.settings_checked(dict(base, performance_mode='ludicrous'))
        for bad in (['auto'], {'k': 'v'}, 123, True, None):
            with self.assertRaises(ValueError):
                engine.settings_checked(dict(base, engine_mode=bad))
            with self.assertRaises(ValueError):
                engine.settings_checked(dict(base, performance_mode=bad))
        # engine_info must also tolerate malformed non-string values safely
        safe_info = rust_engine.engine_info({'engine_mode': ['bad'], 'performance_mode': {'x': 1}})
        self.assertEqual(safe_info['mode'], 'auto')
        self.assertEqual(safe_info['performanceMode'], 'balanced')

    def test_matches_identity_ignores_engine_and_performance_mode_changes(self):
        base_settings = engine.settings_checked(dict(width=0, height=0, ppi=72, quality=80, fit='auto', format='jpg'))
        saved = {
            'template_hash': 'abc',
            'input': 'C:/art',
            'settings': dict(base_settings),
            'naming_schema': 'source_sequence_v1',
            'files': [['a.png', 100, 12345]],
        }
        current_rust_turbo = {
            **saved,
            'settings': dict(base_settings, engine_mode='auto', performance_mode='turbo'),
        }
        current_python = {
            **saved,
            'settings': dict(base_settings, engine_mode='python', performance_mode='balanced'),
        }
        self.assertTrue(parallel_batch.matches_identity(saved, current_rust_turbo, {}))
        self.assertTrue(parallel_batch.matches_identity(current_rust_turbo, current_python, {}))
        self.assertTrue(parallel_batch.matches_identity(current_python, saved, {}))

        # Unrelated setting differences must still fail identity match
        changed_quality = {**saved, 'settings': dict(base_settings, quality=95)}
        self.assertFalse(parallel_batch.matches_identity(saved, changed_quality, {}))

    def test_all_26_blend_modes_and_layer_features_match_python_high_psnr_ssim(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            w, h = 128, 128
            # Textured backdrop & highlight overlay & soft mask
            bg = make_rich_artwork((w, h), transparent=False)
            bg.save(root / 'bg.png')
            overlay = Image.new('RGBA', (w, h), (185, 115, 70, 165))
            overlay.save(root / 'overlay.png')
            mask = Image.new('L', (w, h), 0)
            ImageDraw.Draw(mask).ellipse((12, 12, w - 12, h - 12), fill=235)
            mask.save(root / 'mask.png')
            clip_base = Image.new('RGBA', (w, h), (0, 0, 0, 0))
            ImageDraw.Draw(clip_base).rectangle((20, 20, 108, 108), fill=(110, 160, 210, 220))
            clip_base.save(root / 'clip_base.png')

            curves_lut = [
                [min(255, int(round((i / 255.0) ** 0.85 * 255))) for i in range(256)],
                list(range(256)),
                [max(0, int(round(i * 0.9))) for i in range(256)],
            ]
            color_overlay_lut = [
                [min(255, round(i * 0.7 + 200 * 0.3)) for i in range(256)],
                [min(255, round(i * 0.7 + 80 * 0.3)) for i in range(256)],
                [min(255, round(i * 0.7 + 120 * 0.3)) for i in range(256)],
            ]

            quad = [[16.0, 18.0], [112.0, 12.0], [108.0, 114.0], [18.0, 110.0]]
            scenes = []
            for idx, mode in enumerate(sorted(blend_modes.SUPPORTED_MODES)):
                scenes.append({
                    'name': f'blend_{idx}_{mode}',
                    'width': w,
                    'height': h,
                    'ops': [
                        {'kind': 'static', 'asset': 'bg.png'},
                        {
                            'kind': 'slot',
                            'native_size': [96, 96],
                            'quad': quad,
                            'mask': 'mask.png',
                            'opacity': 220,
                            'blend': mode,
                            'blend_if': [15, 45, 210, 245] if idx % 3 == 0 else None,
                            'curves_lut': curves_lut if idx % 4 == 0 else None,
                            'color_overlay_lut': color_overlay_lut if idx % 5 == 0 else None,
                            'shadow': {'dx': 3.0, 'dy': 4.0, 'blur': 6.0, 'spread': 1.0, 'opacity': 45.0, 'color': [15, 20, 30]} if idx % 6 == 0 else None,
                        },
                        {'kind': 'static', 'asset': 'overlay.png', 'opacity': 120, 'blend': mode},
                    ],
                })
            # Add clipstack (static base & dynamic slot base) + pass_through group scene
            scenes.append({
                'name': 'complex_tree',
                'width': w,
                'height': h,
                'ops': [
                    {'kind': 'static', 'asset': 'bg.png'},
                    {
                        'kind': 'clipstack',
                        'base': 'clip_base.png',
                        'blend': 'normal',
                        'ops': [
                            {'kind': 'static', 'asset': 'overlay.png', 'blend': 'soft_light', 'opacity': 180},
                        ],
                    },
                    {
                        'kind': 'clipstack',
                        'base_op': {'kind': 'slot', 'native_size': [96, 96], 'quad': quad, 'opacity': 255},
                        'blend': 'multiply',
                        'ops': [
                            {'kind': 'static', 'asset': 'overlay.png', 'blend': 'screen', 'opacity': 140},
                        ],
                    },
                    {
                        'kind': 'group',
                        'blend': 'pass_through',
                        'mask': 'mask.png',
                        'opacity': 190,
                        'ops': [
                            {'kind': 'static', 'asset': 'overlay.png', 'blend': 'multiply', 'opacity': 150},
                        ],
                    },
                ],
            })

            manifest = root / 'template.json'
            engine.write_json(manifest, {'version': engine.VERSION, 'workbench': True, 'scenes': scenes})
            renderer = engine.Renderer(manifest)
            self.addCleanup(renderer.close)

            art = make_rich_artwork((96, 96), transparent=True)
            min_psnr = float('inf')
            min_ssim = 1.0
            for scene in renderer.data['scenes']:
                rust_img = renderer.render_scene(scene, art, 'stretch', {}, fit_policy=2, placement={'normal_print_blend': False})
                py_img = renderer.render_scene(scene, art, 'stretch', {}, fit_policy=2, placement={'engine_mode': 'python', 'normal_print_blend': False})
                psnr = compute_psnr(rust_img, py_img)
                ssim = compute_ssim(rust_img, py_img)
                min_psnr = min(min_psnr, psnr)
                min_ssim = min(min_ssim, ssim)
                self.assertGreaterEqual(psnr, 45.0, f"{scene['name']} PSNR={psnr:.2f}")
                self.assertGreaterEqual(ssim, 0.999, f"{scene['name']} SSIM={ssim:.6f}")

    def test_all_fit_modes_rotations_placements_and_target_resize_match_python(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            w, h = 160, 120
            Image.new('RGBA', (w, h), (225, 220, 210, 255)).save(root / 'bg.png')
            quad = [[20.0, 15.0], [140.0, 15.0], [140.0, 105.0], [20.0, 105.0]]
            manifest = root / 'template.json'
            engine.write_json(manifest, {
                'version': engine.VERSION,
                'workbench': True,
                'scenes': [{'name': 's1', 'width': w, 'height': h, 'ops': [
                    {'kind': 'static', 'asset': 'bg.png'},
                    {'kind': 'slot', 'native_size': [120, 90], 'quad': quad, 'opacity': 255},
                ]}],
            })
            art_path = root / 'art.png'
            make_rich_artwork((180, 100), transparent=True).save(art_path)
            renderer = engine.Renderer(manifest)
            self.addCleanup(renderer.close)

            cases = [
                dict(fit='auto', fit_policy=2, orientation='original', rotation=0, scale=100, offset_x=0, offset_y=0, trim=False, brightness=0, width=0, height=0, format='png'),
                dict(fit='auto', fit_policy=1, orientation='auto', rotation=0, scale=100, offset_x=0, offset_y=0, trim=False, brightness=15, width=0, height=0, format='png'),
                dict(fit='contain', fit_policy=2, orientation='cw90', rotation=25, scale=80, offset_x=15, offset_y=-10, trim=True, brightness=-10, width=0, height=0, format='png'),
                dict(fit='cover', fit_policy=2, orientation='ccw90', rotation=0, scale=130, offset_x=-20, offset_y=15, trim=False, brightness=0, width=100, height=100, format='jpg'),
                dict(fit='cover_bleed', fit_policy=2, orientation='rotate180', rotation=-18, scale=100, offset_x=0, offset_y=0, trim=False, brightness=0, width=0, height=0, format='jpg'),
                dict(fit='stretch', fit_policy=2, orientation='original', rotation=0, scale=120, offset_x=30, offset_y=20, trim=False, brightness=5, width=120, height=80, format='png'),
            ]
            for cfg in cases:
                with self.subTest(cfg=cfg):
                    rust_res = list(renderer.render(art_path, dict(cfg, engine_mode='auto')))[0][1]
                    py_res = list(renderer.render(art_path, dict(cfg, engine_mode='python')))[0][1]
                    self.assertEqual(rust_res.size, py_res.size)
                    self.assertEqual(rust_res.mode, py_res.mode)
                    psnr = compute_psnr(rust_res, py_res)
                    ssim = compute_ssim(rust_res, py_res)
                    self.assertGreaterEqual(psnr, 45.0, f'PSNR={psnr:.2f} for {cfg}')
                    self.assertGreaterEqual(ssim, 0.999, f'SSIM={ssim:.6f} for {cfg}')
                    rust_res.close()
                    py_res.close()

    def test_jpg_dpi_subsampling_and_png_fast_phys_exactness(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src = root / 'input'; src.mkdir()
            out_jpg = root / 'out_jpg'; out_jpg.mkdir()
            out_png = root / 'out_png'; out_png.mkdir()
            cache = root / 'cache'; cache.mkdir()

            make_rich_artwork((120, 120), transparent=True).save(src / 'sku1.png')
            Image.new('RGBA', (100, 100), (240, 235, 230, 255)).save(cache / 'bg.png')
            manifest = cache / 'template.json'
            engine.write_json(manifest, {
                'version': engine.VERSION,
                'workbench': True,
                'scenes': [{
                    'name': '1', 'width': 100, 'height': 100, 'slots': 1,
                    'ops': [
                        {'kind': 'static', 'asset': 'bg.png'},
                        {'kind': 'slot', 'native_size': [80, 80], 'quad': [[10, 10], [90, 10], [90, 90], [10, 90]], 'opacity': 255},
                    ],
                }],
            })

            # 1. JPG batch: DPI=(72,72) & subsampling=0 (4:4:4)
            jpg_settings = engine.settings_checked(dict(width=0, height=0, ppi=72, quality=80, fit='auto', format='jpg', engine_mode='auto'))
            dest_j, _ = engine.batch(manifest, src, out_jpg, jpg_settings)
            jpg_file, = list(dest_j.rglob('*.jpg'))
            with Image.open(jpg_file) as saved_jpg:
                self.assertEqual(saved_jpg.mode, 'RGB')
                self.assertEqual(saved_jpg.size, (100, 100))
                self.assertEqual(saved_jpg.info.get('dpi'), (72, 72))
                self.assertEqual(JpegImagePlugin.get_sampling(saved_jpg), 0)

            # 2. PNG batch: pHYs DPI=300 & lossless pixel match vs Python PNG
            png_settings = engine.settings_checked(dict(width=0, height=0, ppi=300, quality=100, fit='auto', format='png', engine_mode='auto'))
            dest_p, _ = engine.batch(manifest, src, out_png, png_settings)
            png_file, = list(dest_p.rglob('*.png'))
            with Image.open(png_file) as saved_png:
                self.assertEqual(saved_png.mode, 'RGBA')
                self.assertEqual(saved_png.size, (100, 100))
                self.assertAlmostEqual(saved_png.info['dpi'][0], 300.0, places=1)
                self.assertAlmostEqual(saved_png.info['dpi'][1], 300.0, places=1)

            # Direct encode_png_fast pixel-exact roundtrip
            sample = make_rich_artwork((64, 48), transparent=True)
            raw_png = rust_engine.encode_png_fast_bytes(sample, dpi=150)
            png_direct = root / 'direct.png'
            png_direct.write_bytes(raw_png)
            with Image.open(png_direct) as decoded:
                self.assertEqual(decoded.tobytes(), sample.tobytes())
                self.assertAlmostEqual(decoded.info['dpi'][0], 150.0, places=1)

    def test_automatic_seamless_fallback_for_all_unsupported_features(self):
        base_tpl = {'version': 5, 'workbench': True}
        simple_slot = {'kind': 'slot', 'native_size': [40, 40], 'quad': [[0, 0], [40, 0], [40, 40], [0, 40]]}
        art = Image.new('RGBA', (40, 40), (200, 100, 50, 255))

        # Baseline eligible (including acrylic=True on scenes without chain/stake ops)
        self.assertTrue(rust_engine.can_render_scene(base_tpl, {'width': 40, 'height': 40, 'ops': [simple_slot]}, art, {'engine_mode': 'auto'}))
        self.assertTrue(rust_engine.can_render_scene(base_tpl, {'width': 40, 'height': 40, 'ops': [simple_slot]}, art, {'acrylic': True}))
        self.assertTrue(rust_engine.can_render_scene(base_tpl, {'width': 40, 'height': 40, 'ops': [simple_slot]}, art, {'acrylic': True, 'match_hanging': True}))

        # All explicit fallback conditions
        unsupported_cases = [
            ('engine_mode=python', base_tpl, {'ops': [simple_slot]}, art, {'engine_mode': 'python'}),
            ('version<=3', {'version': 3, 'workbench': True}, {'ops': [simple_slot]}, art, {}),
            ('triptych_dict', base_tpl, {'ops': [simple_slot]}, {'left': art, 'center': art, 'right': art}, {}),
            ('artwork_role', base_tpl, {'ops': [{**simple_slot, 'artwork_role': 'left'}]}, art, {}),
            ('warp', base_tpl, {'ops': [{**simple_slot, 'warp': 'warp_0001.npz'}]}, art, {}),
            ('gaussian_filter', base_tpl, {'ops': [{**simple_slot, 'gaussian_filter': {'radius': 2, 'opacity': 1.0}}]}, art, {}),
            ('hanging_chain', base_tpl, {'ops': [{'kind': 'hanging_chain', 'asset': 'a.png'}]}, art, {'match_hanging': True}),
            ('unmatched_asset', base_tpl, {'ops': [{'kind': 'group', 'ops': [], 'unmatched_asset': 'u.png'}]}, art, {}),
            ('stake', base_tpl, {'ops': [{**simple_slot, 'stake': {'asset': 'r.png'}}]}, art, {'match_hanging': True}),
            ('adjustment', base_tpl, {'ops': [{'kind': 'adjustment', 'lut': list(range(256))}]}, art, {}),
            ('dimension_axis', base_tpl, {'ops': [{'kind': 'group', 'ops': [], 'dimension_axis': 'horizontal'}]}, art, {}),
        ]
        for label, tpl, scene, artwork, settings in unsupported_cases:
            with self.subTest(case=label):
                self.assertFalse(rust_engine.can_render_scene(tpl, scene, artwork, settings))

        # Verify exception during Rust render transparently falls back to Python
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            manifest = root / 'template.json'
            engine.write_json(manifest, {
                'version': 5, 'workbench': True,
                'scenes': [{'name': 's', 'width': 40, 'height': 40, 'ops': [simple_slot]}],
            })
            renderer = engine.Renderer(manifest)
            self.addCleanup(renderer.close)
            with patch.object(rust_engine.RustTemplateHandle, 'render_scene', side_effect=rust_engine.RustEngineError('simulated fault')):
                out = renderer.render_scene(renderer.data['scenes'][0], art, 'stretch', {})
            self.assertEqual(out.getpixel((20, 20)), (200, 100, 50, 255))

        # Verify unavailable DLL transparently falls back to Python
        with patch.object(rust_engine, 'is_available', return_value=False):
            self.assertFalse(rust_engine.can_render_scene(base_tpl, {'ops': [simple_slot]}, art, {}))
            self.assertEqual(rust_engine.engine_info()['active'], 'python')

    def test_parallel_batch_worker_count_and_thread_priority_policy(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src = root / 'input'; src.mkdir()
            cache = root / 'cache'; cache.mkdir()
            Image.new('RGBA', (24, 24), (100, 150, 200, 255)).save(src / 'a.png')
            manifest = cache / 'template.json'
            engine.write_json(manifest, {
                'version': 5, 'workbench': True,
                'scenes': [{'name': '1', 'width': 24, 'height': 24, 'slots': 1,
                            'ops': [{'kind': 'slot', 'native_size': [24, 24], 'quad': [[0, 0], [24, 0], [24, 24], [0, 24]]}]}],
            })
            base = dict(width=0, height=0, ppi=72, quality=85, fit='stretch', format='jpg')

            seen = []
            orig_tpe = parallel_batch.ThreadPoolExecutor
            def spy_tpe(*args, **kwargs):
                seen.append((kwargs.get('max_workers'), kwargs.get('initializer')))
                return orig_tpe(*args, **kwargs)

            with patch.object(parallel_batch, 'ThreadPoolExecutor', spy_tpe):
                # Default balanced Rust -> workers=3 + below_normal initializer
                out1 = root / 'out1'; out1.mkdir()
                engine.batch(manifest, src, out1, dict(base, engine_mode='auto', performance_mode='balanced'))
                # Turbo Rust -> workers=4 + initializer=None
                out2 = root / 'out2'; out2.mkdir()
                engine.batch(manifest, src, out2, dict(base, engine_mode='auto', performance_mode='turbo'))
                # Python mode -> workers=2 + initializer=None
                out3 = root / 'out3'; out3.mkdir()
                engine.batch(manifest, src, out3, dict(base, engine_mode='python', performance_mode='turbo'))

            expected_balanced = parallel_batch.default_rust_workers('balanced')
            expected_turbo = parallel_batch.default_rust_workers('turbo')
            self.assertGreaterEqual(expected_balanced, 3)
            self.assertGreaterEqual(expected_turbo, 4)
            self.assertGreaterEqual(expected_turbo, expected_balanced)
            self.assertEqual(seen[0], (expected_balanced, rust_engine.set_current_thread_below_normal))
            self.assertEqual(seen[1], (expected_turbo, None))
            self.assertEqual(seen[2], (2, None))

            # Python mode still enforces workers <= 2
            with self.assertRaises(ValueError):
                engine.batch(manifest, src, root / 'out_bad', dict(base, engine_mode='python'), workers=3)

    def test_concurrent_multithreaded_rendering_on_shared_handle(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            Image.new('RGBA', (64, 64), (220, 220, 220, 255)).save(root / 'bg.png')
            manifest = root / 'template.json'
            engine.write_json(manifest, {
                'version': 5, 'workbench': True,
                'scenes': [{'name': 's', 'width': 64, 'height': 64, 'ops': [
                    {'kind': 'static', 'asset': 'bg.png'},
                    {'kind': 'slot', 'native_size': [48, 48], 'quad': [[8, 8], [56, 8], [56, 56], [8, 56]], 'opacity': 255},
                ]}],
            })
            renderer = engine.Renderer(manifest)
            art = make_rich_artwork((64, 64), transparent=True)
            expected = renderer.render_scene(renderer.data['scenes'][0], art, 'auto', {}).tobytes()
            with ThreadPoolExecutor(max_workers=8) as pool:
                outputs = list(pool.map(
                    lambda _: renderer.render_scene(renderer.data['scenes'][0], art, 'auto', {}).tobytes(),
                    range(24),
                ))
            self.assertTrue(all(out == expected for out in outputs))
            renderer.close()

    @unittest.skipUnless(FIXTURE_PSDS.is_dir() and FIXTURE_ARTWORKS.is_dir(), 'real PSD fixtures unavailable')
    def test_real_psd_fixtures_rust_vs_python_psnr_and_ssim(self):
        import catalog
        psd_candidates = [
            FIXTURE_PSDS / '01_长方形银色_日常.psd',
            FIXTURE_PSDS / 'P007-胸针-实际图案透视修正版.psd',
        ]
        artworks = [p for p in (
            FIXTURE_ARTWORKS / 'art_01_1__2383_.png',
            FIXTURE_ARTWORKS / 'art_11_1975_Star.png',
        ) if p.is_file()]
        if not artworks:
            artworks = sorted(FIXTURE_ARTWORKS.glob('*.png'))[:2]
        self.assertTrue(artworks, 'no fixture artworks found')

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            tested_scenes = 0
            for psd_path in psd_candidates:
                if not psd_path.is_file():
                    continue
                thumbs = root / (psd_path.stem + '_thumbs')
                thumbs.mkdir()
                compiled_dir = root / (psd_path.stem + '_tpl')
                compiled_dir.mkdir()
                info = catalog.inspect(str(psd_path), thumbs)
                catalog.compile_template(info, compiled_dir)
                manifest = compiled_dir / 'template.json'
                renderer = engine.Renderer(manifest)
                try:
                    for art_path in artworks:
                        rust_imgs = dict(renderer.render(art_path, dict(
                            width=0, height=0, ppi=72, quality=80, fit='auto', fit_policy=2,
                            format='jpg', orientation='original', rotation=0, engine_mode='auto',
                        )))
                        py_imgs = dict(renderer.render(art_path, dict(
                            width=0, height=0, ppi=72, quality=80, fit='auto', fit_policy=2,
                            format='jpg', orientation='original', rotation=0, engine_mode='python',
                        )))
                        for name in rust_imgs:
                            psnr = compute_psnr(rust_imgs[name], py_imgs[name])
                            ssim = compute_ssim(rust_imgs[name], py_imgs[name])
                            tested_scenes += 1
                            self.assertGreaterEqual(psnr, 45.0, f'{psd_path.name}/{name}/{art_path.name}: PSNR={psnr:.2f}')
                            self.assertGreaterEqual(ssim, 0.999, f'{psd_path.name}/{name}/{art_path.name}: SSIM={ssim:.6f}')
                            rust_imgs[name].close()
                            py_imgs[name].close()
                finally:
                    renderer.close()
            self.assertGreater(tested_scenes, 0)

    def test_p0_mismatched_mask_and_asset_dimensions_do_not_crash_python(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            Image.new('RGBA', (16, 16), (100, 120, 140, 255)).save(root / 'ok.png')
            Image.new('RGBA', (8, 8), (255, 0, 0, 255)).save(root / 'small_rgba.png')
            Image.new('L', (8, 8), 200).save(root / 'small_mask.png')

            bad_manifests = [
                ('group_mask', {
                    'version': 5, 'workbench': True,
                    'scenes': [{'name': 's', 'width': 16, 'height': 16, 'ops': [
                        {'kind': 'group', 'mask': 'small_mask.png', 'ops': [
                            {'kind': 'static', 'asset': 'ok.png'},
                        ]},
                    ]}],
                }),
                ('static_asset', {
                    'version': 5, 'workbench': True,
                    'scenes': [{'name': 's', 'width': 16, 'height': 16, 'ops': [
                        {'kind': 'static', 'asset': 'small_rgba.png'},
                    ]}],
                }),
                ('clipstack_base', {
                    'version': 5, 'workbench': True,
                    'scenes': [{'name': 's', 'width': 16, 'height': 16, 'ops': [
                        {'kind': 'clipstack', 'base': 'small_rgba.png', 'ops': [
                            {'kind': 'static', 'asset': 'ok.png'},
                        ]},
                    ]}],
                }),
                ('slot_mask', {
                    'version': 5, 'workbench': True,
                    'scenes': [{'name': 's', 'width': 16, 'height': 16, 'ops': [
                        {'kind': 'slot', 'native_size': [16, 16], 'quad': [[0, 0], [16, 0], [16, 16], [0, 16]], 'mask': 'small_mask.png'},
                    ]}],
                }),
            ]
            for label, data in bad_manifests:
                with self.subTest(case=label):
                    mpath = root / f'{label}.json'
                    engine.write_json(mpath, data)
                    with self.assertRaises(rust_engine.RustEngineError):
                        rust_engine.RustTemplateHandle(mpath)

    def test_p0_renderer_zero_reference_cycle_and_close_semantics(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            Image.new('RGBA', (32, 32), (200, 200, 200, 255)).save(root / 'bg.png')
            manifest = root / 'template.json'
            engine.write_json(manifest, {
                'version': 5, 'workbench': True,
                'scenes': [{'name': 's', 'width': 32, 'height': 32, 'ops': [
                    {'kind': 'static', 'asset': 'bg.png'},
                    {'kind': 'slot', 'native_size': [24, 24], 'quad': [[4, 4], [28, 4], [28, 28], [4, 28]]},
                ]}],
            })
            renderer = engine.Renderer(manifest)
            art = Image.new('RGBA', (24, 24), (255, 80, 40, 255))
            # Force Rust handle creation
            im = renderer.render_scene(renderer.data['scenes'][0], art, 'stretch', {})
            im.close()
            handle = renderer._rust_handle
            self.assertIsNotNone(handle)
            self.assertTrue(handle.is_open)

            # Shallow copy (like scaled_preview) must NOT own or close the handle
            shallow = copy.copy(renderer)
            self.assertIsNone(shallow._get_rust_handle())
            shallow.close()
            self.assertTrue(handle.is_open)
            del shallow

            # After close(), handle is closed and _get_rust_handle returns None
            renderer.close()
            self.assertFalse(handle.is_open)
            self.assertIsNone(renderer._get_rust_handle())

            # Zero self-reference cycle: weakref must clear without needing cyclic leaks
            ref = weakref.ref(renderer)
            del handle
            del renderer
            gc.collect()
            self.assertIsNone(ref(), 'Renderer leaked due to self-reference cycle')

    def test_p0_fixed_images_thread_safety_and_engine_mode_key(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            Image.new('RGBA', (32, 32), (210, 220, 230, 255)).save(root / 'fixed.png')
            Image.new('RGBA', (32, 32), (180, 180, 180, 255)).save(root / 'bg.png')
            manifest = root / 'template.json'
            engine.write_json(manifest, {
                'version': 5, 'workbench': True,
                'scenes': [
                    {'name': 'fixed_s', 'width': 32, 'height': 32, 'fixed': True, 'ops': [{'kind': 'static', 'asset': 'fixed.png'}]},
                    {'name': 'dyn_s', 'width': 32, 'height': 32, 'ops': [
                        {'kind': 'static', 'asset': 'bg.png'},
                        {'kind': 'slot', 'native_size': [24, 24], 'quad': [[4, 4], [28, 4], [28, 28], [4, 28]]},
                    ]},
                ],
            })
            art_path = root / 'art.png'
            Image.new('RGBA', (24, 24), (200, 50, 90, 255)).save(art_path)
            renderer = engine.Renderer(manifest)
            self.addCleanup(renderer.close)

            def render_once(idx):
                mode = 'auto' if idx % 2 == 0 else 'python'
                cfg = dict(width=0, height=0, ppi=72, quality=85, fit='stretch', format='png', engine_mode=mode)
                imgs = list(renderer.render(art_path, cfg))
                self.assertEqual(len(imgs), 2)
                for _, img in imgs:
                    img.close()
                return True

            with ThreadPoolExecutor(max_workers=6) as pool:
                results = list(pool.map(render_once, range(24)))
            self.assertTrue(all(results))
            self.assertEqual(len(renderer._fixed_settings), 5)

    @unittest.skipUnless(os.name == 'nt', 'Win32 thread priority API only on Windows')
    def test_p1_windows_thread_priority_below_normal_and_restore(self):
        observed = {}

        def worker():
            observed['initial'] = rust_engine.get_current_thread_priority()
            observed['set_low_ok'] = rust_engine.set_current_thread_below_normal()
            observed['after_low'] = rust_engine.get_current_thread_priority()
            observed['set_norm_ok'] = rust_engine.set_current_thread_normal()
            observed['after_norm'] = rust_engine.get_current_thread_priority()

        t = threading.Thread(target=worker)
        t.start()
        t.join(timeout=10)
        self.assertFalse(t.is_alive())
        self.assertTrue(observed['set_low_ok'])
        self.assertEqual(observed['after_low'], -1)
        self.assertTrue(observed['set_norm_ok'])
        self.assertEqual(observed['after_norm'], 0)

    def test_p1_non_group_pass_through_falls_back_to_python(self):
        tpl = {'version': 5, 'workbench': True}
        art = Image.new('RGBA', (32, 32), (180, 90, 60, 255))
        # Group with pass_through is supported
        self.assertTrue(rust_engine.can_render_scene(
            tpl,
            {'width': 32, 'height': 32, 'ops': [{'kind': 'group', 'blend': 'pass_through', 'ops': [{'kind': 'static', 'asset': 'a.png'}]}]},
            art,
            {'engine_mode': 'auto'},
        ))
        # Non-group nodes with pass_through must return False
        for bad_op in (
            {'kind': 'static', 'asset': 'a.png', 'blend': 'pass_through'},
            {'kind': 'slot', 'native_size': [32, 32], 'quad': [[0, 0], [32, 0], [32, 32], [0, 32]], 'blend': 'pass_through'},
            {'kind': 'clipstack', 'base': 'a.png', 'blend': 'pass_through', 'ops': []},
        ):
            with self.subTest(kind=bad_op['kind']):
                self.assertFalse(rust_engine.can_render_scene(tpl, {'width': 32, 'height': 32, 'ops': [bad_op]}, art, {'engine_mode': 'auto'}))

        # Rust FFI also rejects non-group pass_through directly, while Renderer falls back cleanly
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            Image.new('RGBA', (32, 32), (120, 140, 160, 255)).save(root / 'bg.png')
            manifest = root / 'template.json'
            engine.write_json(manifest, {
                'version': 5, 'workbench': True,
                'scenes': [{'name': 's', 'width': 32, 'height': 32, 'ops': [
                    {'kind': 'static', 'asset': 'bg.png', 'blend': 'pass_through'},
                ]}],
            })
            handle = rust_engine.RustTemplateHandle(manifest)
            try:
                with self.assertRaises(rust_engine.RustEngineError):
                    handle.render_scene(0, {'width': 32, 'height': 32}, None)
            finally:
                handle.close()

            renderer = engine.Renderer(manifest)
            self.addCleanup(renderer.close)
            with self.assertRaises(ValueError):
                renderer.render_scene(renderer.data['scenes'][0], art, 'stretch', {})

    def test_p1_full_fallback_template_keeps_two_workers_and_balanced_matches_turbo(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src = root / 'input'; src.mkdir()
            cache = root / 'cache'; cache.mkdir()
            Image.new('RGBA', (24, 24), (100, 150, 200, 255)).save(src / 'a.png')
            Image.new('RGBA', (24, 24), (240, 240, 240, 255)).save(cache / 'bg.png')
            # Template whose only scene uses an adjustment layer (100% Python fallback)
            fallback_manifest = cache / 'fallback.json'
            engine.write_json(fallback_manifest, {
                'version': 5, 'workbench': True,
                'scenes': [{'name': '1', 'width': 24, 'height': 24, 'slots': 0, 'ops': [
                    {'kind': 'static', 'asset': 'bg.png'},
                    {'kind': 'adjustment', 'lut': list(range(256))},
                ]}],
            })
            base = dict(width=0, height=0, ppi=72, quality=85, fit='stretch', format='jpg')
            seen = []
            orig_tpe = parallel_batch.ThreadPoolExecutor
            def spy_tpe(*args, **kwargs):
                seen.append((kwargs.get('max_workers'), kwargs.get('initializer')))
                return orig_tpe(*args, **kwargs)
            with patch.object(parallel_batch, 'ThreadPoolExecutor', spy_tpe):
                out_fb = root / 'out_fb'; out_fb.mkdir()
                engine.batch(fallback_manifest, src, out_fb, dict(base, engine_mode='auto', performance_mode='turbo'))
            self.assertEqual(seen, [(2, None)])
            with self.assertRaises(ValueError):
                engine.batch(fallback_manifest, src, root / 'out_fb_bad', dict(base, engine_mode='auto'), workers=3)

            # Balanced vs turbo on a multi-layer Rust scene must produce identical pixels
            rust_manifest = cache / 'rust.json'
            Image.new('RGBA', (128, 128), (220, 215, 210, 255)).save(cache / 'bg128.png')
            engine.write_json(rust_manifest, {
                'version': 5, 'workbench': True,
                'scenes': [{'name': '1', 'width': 128, 'height': 128, 'slots': 1, 'ops': [
                    {'kind': 'static', 'asset': 'bg128.png'},
                    {
                        'kind': 'slot', 'native_size': [96, 96],
                        'quad': [[16, 16], [112, 16], [112, 112], [16, 112]],
                        'blend': 'multiply', 'opacity': 230,
                        'shadow': {'dx': 3.0, 'dy': 4.0, 'blur': 8.0, 'spread': 1.0, 'opacity': 50.0, 'color': [0, 0, 0]},
                    },
                ]}],
            })
            art = make_rich_artwork((96, 96), transparent=True)
            renderer = engine.Renderer(rust_manifest)
            self.addCleanup(renderer.close)
            img_bal = renderer.render_scene(renderer.data['scenes'][0], art, 'auto', {}, placement={'performance_mode': 'balanced'})
            img_tur = renderer.render_scene(renderer.data['scenes'][0], art, 'auto', {}, placement={'performance_mode': 'turbo'})
            self.assertEqual(img_bal.tobytes(), img_tur.tobytes())
            img_bal.close()
            img_tur.close()

    def test_service_save_preferences_resume_and_overview_cleanup(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            app = Service(root / 'data')
            base_settings = dict(app.preferences['settings'], engine_mode='python', performance_mode='turbo')
            res = app.save_preferences({'settings': base_settings})
            self.assertTrue(res['ok'])
            self.assertEqual(res['renderEngine']['active'], 'python')
            self.assertEqual(res['renderEngine']['mode'], 'python')
            self.assertEqual(res['renderEngine']['performanceMode'], 'turbo')

            # Resume injects current engine_mode/performance_mode onto legacy batch settings
            batch_dir = root / 'legacy_batch'
            batch_dir.mkdir()
            legacy_settings = engine.settings_checked(dict(width=0, height=0, ppi=72, quality=85, fit='auto', format='jpg'))
            engine.write_json(batch_dir / '运行状态.json', {
                'identity': {
                    'input': str(root / 'art'),
                    'settings': legacy_settings,
                    'files': [['a.png', 10, 100]],
                },
                'records': {},
            })
            app.history = [{
                'path': str(batch_dir),
                'template_ids': ['tpl1'],
                'output': str(root / 'out'),
            }]
            captured = {}
            def fake_batch(ids, inp, out, st, limit, resume=None, scene_selection=None):
                captured['settings'] = dict(st)
                return {'ok': True}
            with patch.object(app, 'batch', side_effect=fake_batch):
                app.resume(str(batch_dir))
            self.assertEqual(captured['settings']['engine_mode'], 'python')
            self.assertEqual(captured['settings']['performance_mode'], 'turbo')

            # Service.overview() closes its Renderer in finally even if rendering fails
            tpl_dir = root / 'tpl_ov'; tpl_dir.mkdir()
            Image.new('RGBA', (32, 32), (200, 200, 200, 255)).save(tpl_dir / 'bg.png')
            ov_manifest = tpl_dir / 'template.json'
            engine.write_json(ov_manifest, {
                'version': 5, 'workbench': True,
                'scenes': [{'name': 's1', 'width': 32, 'height': 32, 'ops': [{'kind': 'static', 'asset': 'bg.png'}]}],
            })
            art_file = root / 'ov_art.png'
            Image.new('RGBA', (24, 24), (255, 0, 0, 255)).save(art_file)
            app.templates = [{
                'id': 'ov1', 'name': 'ov_tpl', 'path': str(tpl_dir / 'dummy.psd'),
                'digest': '0' * 64, 'scenes': [{'id': 's1', 'name': 's1', 'mode': 'fixed'}],
            }]
            closed_flags = []
            orig_close = engine.Renderer.close
            def spy_close(self_r):
                closed_flags.append(True)
                return orig_close(self_r)
            with patch.object(app, 'manifest', return_value=ov_manifest), \
                 patch('service.compatibility.require', return_value=None), \
                 patch.object(engine.Renderer, 'render', side_effect=RuntimeError('boom')), \
                 patch.object(engine.Renderer, 'close', spy_close):
                app.overview('ov1', [str(art_file)], engine.settings_checked(dict(width=0, height=0, ppi=72, quality=85, fit='auto', format='jpg')))
                # Wait for background task thread to finish
                deadline = 0
                while app.task['status'] == 'running' and deadline < 200:
                    threading.Event().wait(0.02)
                    deadline += 1
            self.assertTrue(closed_flags, 'Service.overview must close Renderer in finally')

    def test_artwork_session_direct_png_load_iccp_jpg_and_corrupt_fallback(self):
        from PIL import ImageCms, UnidentifiedImageError
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            w, h = 120, 120
            Image.new('RGBA', (w, h), (235, 230, 225, 255)).save(root / 'bg.png')
            manifest = root / 'template.json'
            engine.write_json(manifest, {
                'version': 5, 'workbench': True,
                'scenes': [
                    {'name': 's1', 'width': w, 'height': h, 'ops': [
                        {'kind': 'static', 'asset': 'bg.png'},
                        {'kind': 'slot', 'native_size': [80, 80], 'quad': [[10, 10], [90, 10], [90, 90], [10, 90]]},
                    ]},
                    {'name': 's2', 'width': w, 'height': h, 'ops': [
                        {'kind': 'static', 'asset': 'bg.png'},
                        {'kind': 'slot', 'native_size': [80, 80], 'quad': [[20, 20], [100, 20], [100, 100], [20, 100]]},
                    ]},
                ],
            })

            # 1. Standard PNG -> direct Rust load + multi-scene session reuse + border-AA/trim/brightness parity
            art_png = root / 'art.png'
            make_rich_artwork((140, 100), transparent=True).save(art_png)
            # 2. JPG -> RustFallbackNeeded -> Pillow load + RustArtworkSession.from_image
            art_jpg = root / 'art.jpg'
            make_rich_artwork((140, 100), transparent=False).convert('RGB').save(art_jpg, format='JPEG', quality=95)
            # 3. PNG with embedded ICC profile -> RustFallbackNeeded -> Pillow ImageCms path
            art_icc = root / 'art_icc.png'
            srgb_bytes = ImageCms.ImageCmsProfile(ImageCms.createProfile('sRGB')).tobytes()
            make_rich_artwork((100, 100), transparent=True).save(art_icc, icc_profile=srgb_bytes)
            # 4. Corrupt / non-image file -> falls back to Pillow -> raises UnidentifiedImageError / OSError
            art_bad = root / 'corrupt.png'
            art_bad.write_bytes(b'not_an_image_at_all')
            art_trunc = root / 'trunc.png'
            art_trunc.write_bytes(b'\x89PNG\r\n\x1a\nnot_a_valid_png')

            with self.assertRaises(rust_engine.RustFallbackNeeded):
                rust_engine.RustArtworkSession.from_file(art_jpg)
            with self.assertRaises(rust_engine.RustFallbackNeeded):
                rust_engine.RustArtworkSession.from_file(art_icc)
            with self.assertRaises(rust_engine.RustFallbackNeeded):
                rust_engine.RustArtworkSession.from_file(art_bad)
            with self.assertRaises(rust_engine.RustFallbackNeeded):
                rust_engine.RustArtworkSession.from_file(art_trunc)

            renderer = engine.Renderer(manifest, lazy_python_assets=True)
            self.addCleanup(renderer.close)
            cfg = dict(width=0, height=0, ppi=72, quality=85, fit='contain', fit_policy=2,
                       trim=True, brightness=12, orientation='original', rotation=0, format='jpg')

            for src_path in (art_png, art_jpg, art_icc):
                with self.subTest(src=src_path.name):
                    rust_out = dict(renderer.render(src_path, dict(cfg, engine_mode='auto')))
                    py_out = dict(renderer.render(src_path, dict(cfg, engine_mode='python')))
                    for name in rust_out:
                        self.assertGreaterEqual(compute_psnr(rust_out[name], py_out[name]), 45.0)
                        self.assertGreaterEqual(compute_ssim(rust_out[name], py_out[name]), 0.999)
                        rust_out[name].close()
                        py_out[name].close()

            with self.assertRaises(UnidentifiedImageError):
                list(renderer.render(art_bad, dict(cfg, engine_mode='auto')))
            with self.assertRaises(OSError):
                list(renderer.render(art_trunc, dict(cfg, engine_mode='auto')))

            # Early generator close must cleanly free RustArtworkSession without leak
            closed_sessions = []
            orig_close = rust_engine.RustArtworkSession.close
            def spy_close(sess):
                closed_sessions.append(True)
                return orig_close(sess)
            with patch.object(rust_engine.RustArtworkSession, 'close', spy_close):
                gen = renderer.render(art_png, dict(cfg, engine_mode='auto'))
                _, first_img = next(gen)
                first_img.close()
                gen.close()
            self.assertTrue(closed_sessions, 'RustArtworkSession must close on early generator close')

    def test_lazy_python_assets_skip_pil_loading_on_rust_and_load_on_fallback(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            Image.new('RGBA', (64, 64), (220, 215, 210, 255)).save(root / 'bg.png')
            manifest = root / 'template.json'
            engine.write_json(manifest, {
                'version': 5, 'workbench': True,
                'scenes': [{'name': 's1', 'width': 64, 'height': 64, 'ops': [
                    {'kind': 'static', 'asset': 'bg.png'},
                    {'kind': 'slot', 'native_size': [48, 48], 'quad': [[8, 8], [56, 8], [56, 56], [8, 56]]},
                ]}],
            })
            art_path = root / 'art.png'
            make_rich_artwork((48, 48), transparent=True).save(art_path)

            renderer = engine.Renderer(manifest, lazy_python_assets=True)
            self.addCleanup(renderer.close)
            self.assertFalse(renderer._python_assets_loaded)

            # Pure Rust render must NOT trigger Python PIL template asset loading
            out = list(renderer.render(art_path, dict(width=0, height=0, ppi=72, quality=85, fit='auto', format='jpg', engine_mode='auto')))
            for _, im in out:
                im.close()
            self.assertFalse(renderer._python_assets_loaded, 'Pure Rust path must keep Python PIL assets unloaded')

            # scaled_preview() or Python fallback transparently loads assets on demand
            preview = renderer.scaled_preview(32)
            self.assertTrue(renderer._python_assets_loaded)
            self.assertIn('bg.png', preview.assets)
            self.assertEqual(preview.assets['bg.png'].size, (32, 32))


if __name__ == '__main__':
    unittest.main()

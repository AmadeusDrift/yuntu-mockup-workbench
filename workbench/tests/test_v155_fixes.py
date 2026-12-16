"""Regression tests for v1.5.5 fixes:
1. FX-free fill_opacity folding (normal + clipped layers + Rust/Python parity + FX/group/special-8 guards).
2. Lazy on-demand scene_quality backfill for legacy templates (v < 6), cache preference, missing-PSD fallback, HTTP API.
3. Fast exact tiled acrylic outline, working-resolution prescaling + attachment point remapping, and Rust fast path.
4. Frontend scene-quality.js UI contract (non-hiding, auto-expand for chain/stake, soft hint).
"""
import copy
import json
import math
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib import request as urlrequest

import numpy as np
from PIL import Image, ImageDraw
from psd_tools import PSDImage
from psd_tools.api.layers import Group, PixelLayer
from psd_tools.constants import BlendMode, Tag

import accessory
import accessory_outline
import catalog
import compatibility
import engine
import rust_engine
import server as workbench_server
from cache import cache_key
from service import Service
from test_effects import Layer
from test_v15_rust_engine import compute_psnr, compute_ssim


class FillOpacityRegressionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='v155-fill-')
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def _compile_and_render(self, layers, size=(16, 16), artwork=None, engine_mode='auto'):
        compiler = engine.Compiler(self.root, 'PRODUCT')
        target_ids = {id(l) for l in layers if l.name == 'PRODUCT' and l.kind == 'smartobject'}
        if target_ids:
            compiler.target_layer_ids = target_ids
        ops = compiler.compile_layers(layers, size, 'scene4')
        manifest = self.root / 'template.json'
        engine.write_json(manifest, {
            'version': engine.VERSION,
            'workbench': True,
            'scenes': [{'name': 'scene4', 'width': size[0], 'height': size[1], 'ops': ops}],
        })
        renderer = engine.Renderer(manifest)
        self.addCleanup(renderer.close)
        art = artwork if artwork is not None else Image.new('RGBA', size, (200, 20, 30, 255))
        return ops, renderer.render_scene(
            renderer.data['scenes'][0], art, 'stretch', {}, placement={'engine_mode': engine_mode}
        )

    def test_fx_free_static_and_clipped_fill_opacity_match_python_and_rust(self):
        size = (16, 16)
        bg = Layer('bg')
        bg.width, bg.height = size
        bg.topil = lambda: Image.new('RGBA', size, (10, 20, 30, 255))

        # Unclipped static layer with opacity=200 and fill_opacity=128 -> eff=round(200*128/255)=100
        tint = Layer('tint')
        tint.width, tint.height = size
        tint.opacity = 200
        tint.fill_opacity = 128
        tint.topil = lambda: Image.new('RGBA', size, (255, 255, 255, 255))

        # Product base + clipped translucent protective film (like chain PSD scene 4: op=255, fill=125)
        product = Layer('PRODUCT', kind='smartobject')
        product.width, product.height = size
        product.tagged_blocks[Tag.SMART_OBJECT_LAYER_DATA1].data = {
            b'Sz  ': {b'Wdth': size[0], b'Hght': size[1]},
            b'Trnf': [0, 0, size[0], 0, size[0], size[1], 0, size[1]],
        }
        film = Layer('图层 7', kind='pixel', clipping=True, opacity=255)
        film.width, film.height = size
        film.fill_opacity = 125
        film.topil = lambda: Image.new('RGBA', size, (255, 255, 255, 255))

        art = Image.new('RGBA', size, (0, 0, 0, 0))
        art.paste((200, 20, 30, 255), (2, 2, 14, 14))

        ops, py_out = self._compile_and_render([bg, tint, product, film], size=size, artwork=art, engine_mode='python')
        clip_op = next(op for op in ops if op['kind'] == 'clipstack')
        self.assertEqual(clip_op['ops'][0]['opacity'], 125)

        # Verify translucent white film blended over red (not solid white 255, not missing 200/20/30)
        px = py_out.getpixel((8, 8))
        expected_r = round(200 * (1 - 125 / 255) + 255 * (125 / 255))
        expected_g = round(20 * (1 - 125 / 255) + 255 * (125 / 255))
        expected_b = round(30 * (1 - 125 / 255) + 255 * (125 / 255))
        self.assertAlmostEqual(px[0], expected_r, delta=1)
        self.assertAlmostEqual(px[1], expected_g, delta=1)
        self.assertAlmostEqual(px[2], expected_b, delta=1)
        self.assertLess(px[1], 200)
        self.assertGreater(px[1], 80)

        # Outside product alpha, background shows bg + tint(eff_opacity=100)
        bg_px = py_out.getpixel((0, 0))
        self.assertAlmostEqual(bg_px[0], round(10 * (1 - 100 / 255) + 255 * (100 / 255)), delta=1)

        if rust_engine.is_available():
            _, rust_out = self._compile_and_render([bg, tint, product, film], size=size, artwork=art, engine_mode='auto')
            diff = np.max(np.abs(np.asarray(py_out, dtype=np.int16) - np.asarray(rust_out, dtype=np.int16)))
            self.assertLessEqual(int(diff), 1)

    def test_disabled_fx_allows_fill_opacity_while_enabled_fx_and_group_reject(self):
        # Disabled FX should allow fill_opacity folding
        disabled_fx = Layer('film_disabled_fx')
        disabled_fx.fill_opacity = 120
        disabled_fx.has_effects = lambda: True
        disabled_fx.effects = [SimpleNamespace(enabled=False, name='DropShadow')]
        ops = engine.Compiler(self.root, 'PRODUCT').compile_layers([disabled_fx], (4, 4), 'test')
        self.assertEqual(len(ops), 1)

        # Enabled FX must remain rejected
        enabled_fx = Layer('film_enabled_fx')
        enabled_fx.fill_opacity = 120
        enabled_fx.has_effects = lambda: True
        enabled_fx.effects = [SimpleNamespace(enabled=True, name='ColorOverlay')]
        with self.assertRaisesRegex(ValueError, '填充不透明度'):
            engine.Compiler(self.root, 'PRODUCT').compile_layers([enabled_fx], (4, 4), 'test')

        # Group with fill_opacity != 255 must remain rejected
        group = Layer('group')
        group.is_group = lambda: True
        group.fill_opacity = 120
        with self.assertRaisesRegex(ValueError, '填充不透明度'):
            engine.Compiler(self.root, 'PRODUCT').compile_layers([group], (4, 4), 'test')

        # Clip base with fill_opacity != 255 must be rejected by check_clip_base
        base = Layer('base')
        base.fill_opacity = 128
        child = Layer('child', clipping=True)
        with self.assertRaisesRegex(ValueError, '剪贴基层不透明度'):
            engine.Compiler(self.root, 'PRODUCT').compile_layers([base, child], (4, 4), 'test')


class LazySceneQualityBackfillTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='v155-quality-')
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def _make_simple_psd(self, name='legacy.psd'):
        psd = PSDImage.new('RGBA', (32, 32))
        PixelLayer.frompil(Image.new('RGBA', (32, 32), (240, 240, 240, 255)), psd, 'bg')
        path = self.root / name
        psd.save(path)
        return path

    def _legacy_template_record(self, ident, path, *, old_version=5):
        sig = catalog.fingerprint(path)
        tpl = {
            'id': ident,
            'name': path.stem,
            'path': str(path),
            'signature': sig,
            'digest': sig['sha256'],
            'canvas': [32, 32],
            'scenes': [{'id': 'document', 'name': '1', 'mode': 'fixed', 'targets': [], 'candidates': []}],
            'warnings': [],
        }
        tpl['compatibility'] = {
            'version': old_version,
            'key': compatibility.key(tpl),
            'status': 'ready',
            'issues': [],
            'warnings': [],
        }
        return tpl

    def test_startup_does_not_scan_legacy_templates_and_backfills_only_selected_one(self):
        psd_a = self._make_simple_psd('a.psd')
        psd_b = self._make_simple_psd('b.psd')
        tpl_a = self._legacy_template_record('tpl_a', psd_a, old_version=5)
        tpl_b = self._legacy_template_record('tpl_b', psd_b, old_version=4)

        data_root = self.root / 'data'
        data_root.mkdir()
        engine.write_json(data_root / 'templates.json', [tpl_a, tpl_b])

        with patch.object(catalog, 'audit', wraps=catalog.audit) as spy_audit:
            svc = Service(data_root)
            self.addCleanup(svc.close)
            snapshot = svc.state()
            # Zero audit calls during startup or state()!
            spy_audit.assert_not_called()
            self.assertEqual(len(snapshot['templates']), 2)
            self.assertEqual(snapshot['templates'][0]['compatibility']['status'], 'pending')

            # Backfill ONLY tpl_a
            res = svc.ensure_template_quality('tpl_a')
            self.assertTrue(res['ok'])
            self.assertTrue(res['refreshed'])
            self.assertFalse(res['fallback'])
            self.assertIn('document', res['scene_quality'])
            self.assertEqual(spy_audit.call_count, 1)

            # tpl_b remains untouched (still legacy version 4)
            stored = json.loads((data_root / 'templates.json').read_text(encoding='utf-8'))
            by_id = {t['id']: t for t in stored}
            self.assertEqual(by_id['tpl_a']['compatibility']['version'], compatibility.VERSION)
            self.assertIn('scene_quality', by_id['tpl_a']['compatibility'])
            self.assertEqual(by_id['tpl_b']['compatibility']['version'], 4)

            # Second call for tpl_a is instant cache hit without re-running audit
            res2 = svc.ensure_template_quality('tpl_a')
            self.assertFalse(res2['refreshed'])
            self.assertEqual(spy_audit.call_count, 1)

    def test_prefers_v5_cache_over_psd_open_and_ignores_v4_cache(self):
        psd_a = self._make_simple_psd('cached.psd')
        tpl = self._legacy_template_record('tpl_cached', psd_a, old_version=5)
        tpl['scenes'] = [{'id': '1', 'name': '1', 'mode': 'replace', 'targets': ['0'], 'candidates': [{'id': '0'}]}]
        data_root = self.root / 'data_cache'
        data_root.mkdir()
        engine.write_json(data_root / 'templates.json', [tpl])

        svc = Service(data_root)
        self.addCleanup(svc.close)
        # Seed a v5 compiled cache containing a hanging_chain op
        cache_dir = svc.cache.root / cache_key(tpl)
        cache_dir.mkdir(parents=True, exist_ok=True)
        engine.write_json(cache_dir / 'template.json', {
            'version': engine.VERSION,
            'workbench': True,
            'source_digest': tpl['digest'],
            'warnings': [],
            'scenes': [{
                'name': '1', 'width': 32, 'height': 32, 'fixed': False,
                'ops': [{'kind': 'hanging_chain'}, {'kind': 'slot', 'native_size': [16, 16], 'quad': [[0, 0], [16, 0], [16, 16], [0, 16]]}],
            }],
        })
        with patch.object(catalog, 'PSDImage', side_effect=AssertionError('must not open PSD when v5 cache exists')):
            res = svc.ensure_template_quality('tpl_cached')
        self.assertTrue(res['ok'])
        self.assertTrue(res['refreshed'])
        self.assertEqual(res['scene_quality']['1'], {'acrylic': True, 'chain': True, 'stake': False})

    def test_missing_psd_returns_safe_fallback_via_http_endpoint(self):
        missing_tpl = {
            'id': 'missing_tpl',
            'name': 'moved',
            'path': str(self.root / 'does_not_exist.psd'),
            'signature': {'bytes': 10, 'mtime': 1, 'sha256': 'deadbeef'},
            'digest': 'deadbeef',
            'canvas': [100, 100],
            'scenes': [
                {'id': '1', 'name': '1', 'mode': 'replace', 'targets': ['0'], 'candidates': [{'id': '0'}]},
                {'id': '2', 'name': '2', 'mode': 'fixed', 'targets': [], 'candidates': []},
                {'id': '3', 'name': '3', 'mode': 'skip', 'targets': [], 'candidates': []},
            ],
            'warnings': [],
            'compatibility': {'version': 4, 'key': 'old', 'status': 'ready', 'issues': [], 'warnings': []},
        }
        data_root = self.root / 'data_missing'
        data_root.mkdir()
        engine.write_json(data_root / 'templates.json', [missing_tpl])

        svc = Service(data_root)
        self.addCleanup(svc.close)
        httpd = workbench_server.create_server(svc, port=0)
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)

        url = f'http://127.0.0.1:{httpd.server_port}/api/template/quality'
        req = urlrequest.Request(
            url,
            data=json.dumps({'id': 'missing_tpl'}).encode('utf-8'),
            headers={'Content-Type': 'application/json', 'X-Workbench': '1'},
            method='POST',
        )
        with urlrequest.urlopen(req, timeout=5) as resp:
            self.assertEqual(resp.status, 200)
            body = json.loads(resp.read().decode('utf-8'))
        self.assertTrue(body['ok'])
        self.assertTrue(body['fallback'])
        self.assertEqual(body['scene_quality'], {
            '1': {'acrylic': True, 'chain': False, 'stake': False},
            '2': {'acrylic': False, 'chain': False, 'stake': False},
        })
        # Persisted template should NOT be corrupted with fake v6 metadata
        stored = json.loads((data_root / 'templates.json').read_text(encoding='utf-8'))
        self.assertEqual(stored[0]['compatibility']['version'], 4)


class AcrylicSpeedAndRustPathTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='v155-acrylic-')
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def _make_transparent_art(self, size=(240, 240)):
        w, h = size
        im = Image.new('RGBA', size, (0, 0, 0, 0))
        d = ImageDraw.Draw(im)
        d.ellipse((w // 8, h // 8, w * 7 // 8, h * 7 // 8), fill=(210, 50, 70, 255))
        d.ellipse((w * 3 // 8, h * 3 // 8, w * 5 // 8, h * 5 // 8), fill=(0, 0, 0, 0))
        return im

    def test_acrylic_preserves_smooth_antialiased_bevel_and_exact_large_radius_edt(self):
        art = self._make_transparent_art((260, 260))
        out = accessory_outline.apply_acrylic(art, 6.0)
        arr = np.asarray(out)
        # Smooth antialiasing: must have intermediate alpha values along outer edge (not binary 0/255)
        alpha = arr[:, :, 3]
        aa_pixels = int(((alpha > 1) & (alpha < 44)).sum())
        self.assertGreater(aa_pixels, 100)
        # Upper-left bevel must be brighter than lower-right bevel
        h, w = alpha.shape
        tl_patch = arr[:h // 2, :w // 2]
        br_patch = arr[h // 2:, w // 2:]
        tl_bevel = tl_patch[(tl_patch[:, :, 3] > 60) & (tl_patch[:, :, 3] < 200)]
        br_bevel = br_patch[(br_patch[:, :, 3] > 60) & (br_patch[:, :, 3] < 200)]
        self.assertGreater(len(tl_bevel), 50)
        self.assertGreater(len(br_bevel), 50)
        self.assertGreater(float(tl_bevel[:, :3].mean()), float(br_bevel[:, :3].mean()) + 20.0)

        # Verify large reach > 48 in _distance_tiles still agrees with brute force
        mask = np.zeros((72, 80), dtype=bool)
        mask[4, 5] = mask[60, 70] = mask[30, 35] = True
        yy, xx = np.indices(mask.shape)
        expected = np.minimum.reduce([np.hypot(yy - y, xx - x) for y, x in zip(*np.nonzero(mask))])
        self.assertTrue(np.allclose(next(accessory_outline._distance_tiles(mask, 65))[3], np.minimum(expected, 65)))

    def test_acrylic_rust_fast_path_runs_once_per_product_and_matches_python_quality(self):
        self.assertTrue(rust_engine.is_available())
        size = (320, 320)
        bg = Image.new('RGBA', size, (240, 242, 245, 255))
        bg.save(self.root / 'bg.png')
        slot1 = {'kind': 'slot', 'native_size': [200, 200], 'quad': [[60, 60], [260, 60], [260, 260], [60, 260]]}
        slot2 = {'kind': 'slot', 'native_size': [200, 200], 'quad': [[30, 40], [290, 50], [280, 290], [40, 280]]}
        manifest = self.root / 'template.json'
        engine.write_json(manifest, {
            'version': engine.VERSION,
            'workbench': True,
            'scenes': [
                {'name': 's1', 'width': size[0], 'height': size[1], 'ops': [{'kind': 'static', 'asset': 'bg.png'}, slot1]},
                {'name': 's2', 'width': size[0], 'height': size[1], 'ops': [{'kind': 'static', 'asset': 'bg.png'}, slot2]},
                {'name': 's3', 'width': size[0], 'height': size[1], 'fixed': True, 'ops': [{'kind': 'static', 'asset': 'bg.png'}]},
            ],
        })
        art_path = self.root / 'art.png'
        self._make_transparent_art((260, 260)).save(art_path)

        renderer = engine.Renderer(manifest)
        self.addCleanup(renderer.close)
        base_settings = engine.settings_checked(dict(
            width=0, height=0, ppi=72, quality=95, fit='auto', format='png', acrylic=True, acrylic_width=3.0
        ))

        # Verify Rust path is hit (using render_scene_prepared for acrylic scenes)
        # and apply_acrylic is invoked ONLY ONCE across all 3 scenes
        prepared_calls = []
        orig_prepared = rust_engine.RustTemplateHandle.render_scene_prepared
        def spy_prepared(self_h, *args, **kwargs):
            prepared_calls.append(args[0])
            return orig_prepared(self_h, *args, **kwargs)

        with patch.object(accessory, 'apply_acrylic', wraps=accessory.apply_acrylic) as spy_acrylic, \
             patch.object(rust_engine.RustTemplateHandle, 'render_scene_prepared', spy_prepared):
            rust_imgs = dict(renderer.render(art_path, dict(base_settings, engine_mode='auto')))
            self.assertEqual(spy_acrylic.call_count, 1)
        self.assertEqual(prepared_calls, [0, 1])

        # Compare Rust output vs Python output: high PSNR & SSIM
        py_imgs = dict(renderer.render(art_path, dict(base_settings, engine_mode='python')))
        for name in ('s1', 's2', 's3'):
            psnr = compute_psnr(rust_imgs[name], py_imgs[name])
            ssim = compute_ssim(rust_imgs[name], py_imgs[name])
            self.assertGreater(psnr, 40.0, f'{name} PSNR too low: {psnr}')
            self.assertGreater(ssim, 0.998, f'{name} SSIM too low: {ssim}')

        # Verify opaque artwork still raises ValueError on Rust acrylic path (never swallowed!)
        opaque_path = self.root / 'opaque.png'
        Image.new('RGB', (200, 200), 'red').save(opaque_path)
        with self.assertRaisesRegex(ValueError, '透明背景'):
            list(renderer.render(opaque_path, dict(base_settings, engine_mode='auto')))

    def test_working_resolution_prescale_remaps_attachment_points_precisely(self):
        # 2400x1800 original with transparent border -> trimmed -> prescaled to max_edge=1200 -> acrylic
        orig = Image.new('RGBA', (2400, 1800), (0, 0, 0, 0))
        d = ImageDraw.Draw(orig)
        d.ellipse((300, 200, 2100, 1600), fill=(180, 40, 60, 255))
        bounds = orig.getchannel('A').getbbox()
        trimmed = accessory.record_trim(orig.crop(bounds), orig, bounds)

        quad = [[100, 120], [500, 110], [510, 480], [90, 490]]
        slot = {'kind': 'slot', 'native_size': [400, 360], 'quad': quad}
        chain_op = {
            'kind': 'hanging_chain', 'asset': 'rope', 'origin': [100, 0], 'bitmap_size': [400, 200],
            'geometry': {'apex': [200, 5], 'ends': [[40, 190], [360, 190]], 'split': 200},
            'product': {'native_size': [400, 360], 'quad': quad},
        }
        scene = {'ops': [chain_op, slot], 'width': 600, 'height': 600, 'name': 'chain'}
        manual = [[0.30, 0.25], [0.70, 0.28]]
        settings = dict(fit='auto', fit_policy=2, orientation='original', rotation=0,
                        acrylic=True, acrylic_width=2.0, match_hanging=True, attachment_points=manual)

        art_full, ctx_full = accessory.prepare_scene_artwork(scene, trimmed, settings, {}, max_edge=None)
        art_fast, ctx_fast = accessory.prepare_scene_artwork(scene, trimmed, settings, {}, max_edge=900)
        self.assertLess(art_fast.width, art_full.width)

        # Project both attachment points to scene world coordinates and assert sub-pixel agreement
        projection = np.asarray([*engine.coefficients(quad, (400, 360)), 1.0]).reshape(3, 3)
        inv_proj = np.linalg.inv(projection)
        pts_world = []
        for art_img, ctx in ((art_full, ctx_full), (art_fast, ctx_fast)):
            _, fitted, pre, _, _ = accessory._layout(art_img, (400, 360), settings, {})
            world = inv_proj @ accessory._placement((400, 360), settings) @ fitted @ pre
            pts_world.append(accessory._mapped(world, ctx['attachment_points']))
        np.testing.assert_allclose(pts_world[0], pts_world[1], atol=1.2)


class FrontendSceneQualityContractTests(unittest.TestCase):
    def test_scene_quality_js_behaviors(self):
        script_path = (Path(__file__).resolve().parents[1] / 'web' / 'scene-quality.js').as_uri()
        node_code = f"""
import assert from 'node:assert/strict';
import {{ createSceneEditing }} from {json.dumps(script_path)};

let state = {{
  settings: {{}},
  scope: 'all',
  art: 'a.png',
  selected: [],
  sceneKey: 'tpl/dig/1',
  fixed: false,
  url: '/art/a.png',
  capabilities: undefined,
  capabilitiesLoading: false,
}};
const esc = (v) => String(v);
const editing = createSceneEditing(() => state);

// 1. Non-fixed scene with missing capabilities never hides acrylic section and shows hint
let html = editing.fields(esc);
assert.ok(html.includes('轮廓与配件'), 'must render section');
assert.ok(html.includes('添加透明亚克力边'), 'must render acrylic checkbox');
assert.ok(!html.includes('data-quality-details open'), 'must not auto-open when no chain/stake');
assert.ok(html.includes('当前模板未检测到独立链条或插杆图层，仅显示亚克力边'), 'must show soft hint');

// 2. Fixed scene renders empty
state.fixed = true;
assert.equal(editing.fields(esc), '');
state.fixed = false;

// 3. Async backfill returns chain: true -> auto-expands <details open> and hides hint
state.capabilities = {{ acrylic: true, chain: true, stake: false }};
html = editing.fields(esc);
assert.ok(html.includes('data-quality-details open'), 'must auto-open when chain=true');
assert.ok(html.includes('让配件跟随印花轮廓'), 'must render attachment checkbox');
assert.ok(!html.includes('未检测到独立链条或插杆图层'), 'must hide hint when chain exists');

// 4. User manually closes details -> stays closed on same scene
editing.setOpen(false);
html = editing.fields(esc);
assert.ok(!html.includes('data-quality-details open'), 'must respect manual collapse');

// 5. Switching to another scene with stake: true -> auto-expands again
state.sceneKey = 'tpl/dig/2';
state.capabilities = {{ acrylic: true, chain: false, stake: true }};
html = editing.fields(esc);
assert.ok(html.includes('data-quality-details open'), 'must auto-open on new stake scene');

// 6. Scene with only acrylic -> closed by default + soft hint
state.sceneKey = 'tpl/dig/3';
state.capabilities = {{ acrylic: true, chain: false, stake: false }};
html = editing.fields(esc);
assert.ok(!html.includes('data-quality-details open'), 'must stay collapsed without chain/stake');
assert.ok(html.includes('当前模板未检测到独立链条或插杆图层，仅显示亚克力边'), 'must show hint');

console.log('SCENE_QUALITY_JS_OK');
"""
        proc = subprocess.run(
            ['node', '--input-type=module', '-e', node_code],
            capture_output=True, text=True, encoding='utf-8', check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
        self.assertIn('SCENE_QUALITY_JS_OK', proc.stdout)


if __name__ == '__main__':
    unittest.main()

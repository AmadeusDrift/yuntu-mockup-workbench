"""Tests for async prefetch/publish pipeline, fast byte validation, stop/error safety, and Rust ROI/prescale."""
import io
import json
import math
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import numpy as np
from PIL import Image, ImageDraw

import engine
import parallel_batch
import rust_engine


def _psnr(img_a: Image.Image, img_b: Image.Image) -> float:
    a = np.asarray(img_a.convert('RGB'), dtype=np.float64)
    b = np.asarray(img_b.convert('RGB'), dtype=np.float64)
    mse = float(np.mean((a - b) ** 2))
    if mse == 0.0:
        return float('inf')
    return 10.0 * math.log10((255.0 ** 2) / mse)


def _make_sample_batch(root: Path, count: int = 8):
    src = root / 'input'
    out = root / 'output'
    cache = root / 'cache'
    for d in (src, out, cache):
        d.mkdir(exist_ok=True)
    for i in range(count):
        im = Image.new('RGBA', (160, 160), (0, 0, 0, 0))
        draw = ImageDraw.Draw(im)
        draw.ellipse((16, 16, 144, 144), fill=((i * 37) % 220 + 20, (i * 53) % 200 + 30, 180, 255))
        im.save(src / f'sku_{i:02d}.png')

    w, h = 320, 320
    bg = Image.new('RGBA', (w, h), (242, 238, 230, 255))
    bg.save(cache / 'bg.png')
    base = Image.new('RGBA', (w, h), (0, 0, 0, 0))
    ImageDraw.Draw(base).rectangle((90, 90, 220, 220), fill=(250, 250, 250, 255))
    base.save(cache / 'clip_base.png')
    manifest = cache / 'template.json'
    engine.write_json(manifest, {
        'version': 5,
        'workbench': True,
        'scenes': [{
            'name': '1',
            'width': w,
            'height': h,
            'slots': 1,
            'ops': [
                {'kind': 'static', 'asset': 'bg.png'},
                {
                    'kind': 'clipstack',
                    'base': 'clip_base.png',
                    'blend': 'normal',
                    'opacity': 255,
                    'ops': [{
                        'kind': 'slot',
                        'native_size': [240, 240],
                        'quad': [[60.0, 60.0], [260.0, 60.0], [260.0, 260.0], [60.0, 260.0]],
                        'opacity': 255,
                    }],
                },
            ],
        }],
    })
    settings = dict(width=240, height=240, ppi=72, quality=80, fit='auto', format='jpg',
                    engine_mode='auto', performance_mode='turbo')
    return manifest, src, out, settings


class AsyncPipelineAndFastValidationTests(unittest.TestCase):
    def test_lightweight_format_validation_catches_corruption_size_and_alpha(self):
        img_rgb = Image.new('RGB', (48, 32), (120, 180, 220))
        buf_jpg = io.BytesIO()
        img_rgb.save(buf_jpg, format='JPEG', quality=85)
        jpg_bytes = buf_jpg.getvalue()

        parallel_batch._validate_encoded_bytes(jpg_bytes, 'jpg', (48, 32), False)
        with self.assertRaisesRegex(ValueError, '尺寸校验失败'):
            parallel_batch._validate_encoded_bytes(jpg_bytes, 'jpg', (48, 33), False)
        with self.assertRaisesRegex(ValueError, '无法解码'):
            parallel_batch._validate_encoded_bytes(jpg_bytes[:-2], 'jpg', (48, 32), False)
        with self.assertRaisesRegex(ValueError, '无法解码'):
            parallel_batch._validate_encoded_bytes(b'notajpeg' + jpg_bytes[8:], 'jpg', (48, 32), False)
        with self.assertRaisesRegex(ValueError, '无法解码'):
            parallel_batch._validate_encoded_bytes(b'', 'jpg', (48, 32), False)

        img_rgba = Image.new('RGBA', (40, 30), (10, 20, 30, 128))
        buf_png_rgba = io.BytesIO()
        img_rgba.save(buf_png_rgba, format='PNG')
        png_rgba = buf_png_rgba.getvalue()
        buf_png_rgb = io.BytesIO()
        img_rgb.resize((40, 30)).save(buf_png_rgb, format='PNG')
        png_rgb = buf_png_rgb.getvalue()

        parallel_batch._validate_encoded_bytes(png_rgba, 'png', (40, 30), True)
        parallel_batch._validate_encoded_bytes(png_rgb, 'png', (40, 30), False)
        with self.assertRaisesRegex(ValueError, '透明通道校验失败'):
            parallel_batch._validate_encoded_bytes(png_rgb, 'png', (40, 30), True)
        with self.assertRaisesRegex(ValueError, '尺寸校验失败'):
            parallel_batch._validate_encoded_bytes(png_rgba, 'png', (41, 30), True)
        with self.assertRaisesRegex(ValueError, '无法解码'):
            parallel_batch._validate_encoded_bytes(png_rgba[:-4], 'png', (40, 30), True)

    def test_async_prefetch_and_publish_overlap_with_concurrent_staging(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            manifest, src, out, settings = _make_sample_batch(root, count=8)

            stage_active = 0
            stage_peak = 0
            prefetch_threads = set()
            stage_lock = threading.Lock()
            real_stage = parallel_batch._stage_product
            real_prefetch = parallel_batch._prefetch_input_to_local

            def spy_prefetch(*args, **kwargs):
                with stage_lock:
                    prefetch_threads.add(threading.current_thread().name)
                time.sleep(0.01)
                return real_prefetch(*args, **kwargs)

            def spy_stage(*args, **kwargs):
                nonlocal stage_active, stage_peak
                with stage_lock:
                    stage_active += 1
                    stage_peak = max(stage_peak, stage_active)
                try:
                    time.sleep(0.04)
                    return real_stage(*args, **kwargs)
                finally:
                    with stage_lock:
                        stage_active -= 1

            progress_counts = []
            with patch.object(parallel_batch, '_prefetch_input_to_local', side_effect=spy_prefetch), \
                    patch.object(parallel_batch, '_stage_product', side_effect=spy_stage):
                dest, state = engine.batch(
                    manifest, src, out, settings,
                    progress=lambda n, total, *_: progress_counts.append(n),
                )

            self.assertEqual(state['status'], '已完成')
            self.assertEqual(len(state['records']), 8)
            self.assertTrue(all(r['status'] == '成功' for r in state['records'].values()))
            self.assertGreaterEqual(stage_peak, 2, 'Publish staging should execute concurrently across products')
            self.assertTrue(any(name.startswith('carousel-prefetch') for name in prefetch_threads))
            self.assertEqual(progress_counts[-1], 8)
            self.assertEqual(list(dest.glob('.upload_*')), [], 'No leftover staging directories allowed')

    def test_stop_and_progress_write_error_leave_no_partial_or_stale_stage_dirs(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            manifest, src, out, settings = _make_sample_batch(root, count=6)

            # 1. Stop mid-batch leaves no .upload_* residue and only complete published sets
            control = engine.Control()
            def stop_at_two(n, total, *args):
                if n >= 2:
                    control.stop.set()
            dest, state = engine.batch(manifest, src, out, settings, control=control, progress=stop_at_two)
            self.assertEqual(state['status'], '已停止')
            self.assertEqual(list(dest.glob('.upload_*')), [])
            for rec in state['records'].values():
                if rec['status'] == '成功':
                    for rel in rec['outputs']:
                        self.assertTrue((dest / rel).is_file())

            # Resume completes the remaining products cleanly
            dest2, state2 = engine.batch(manifest, src, out, settings, resume=dest)
            self.assertEqual(state2['status'], '已完成')
            self.assertEqual(sum(r['status'] == '成功' for r in state2['records'].values()), 6)
            self.assertEqual(list(dest2.glob('.upload_*')), [])

            # 2. ProgressWriteError cleans up all in-flight staging dirs
            out2 = root / 'output_err'
            out2.mkdir()
            real_append = parallel_batch.append_record
            calls = {'n': 0}
            def fail_on_second(journal, name, record):
                calls['n'] += 1
                if calls['n'] == 2:
                    raise parallel_batch.ProgressWriteError('simulated journal failure')
                return real_append(journal, name, record)

            with patch.object(parallel_batch, 'append_record', side_effect=fail_on_second):
                with self.assertRaises(parallel_batch.ProgressWriteError):
                    engine.batch(manifest, src, out2, settings)
            batch_dir, = out2.iterdir()
            self.assertEqual(list(batch_dir.glob('.upload_*')), [])

    def test_rust_clipstack_roi_and_prescale_end_to_end_quality(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            manifest, src, _out, _settings = _make_sample_batch(root, count=1)
            art_path = src / 'sku_00.png'
            renderer = engine.Renderer(manifest, lazy_python_assets=True)
            self.addCleanup(renderer.close)

            for sc in (100, 84):
                opt_img = list(renderer.render(art_path, dict(
                    width=240, height=240, ppi=72, quality=80, fit='auto', fit_policy=2,
                    format='jpg', scale=sc, engine_mode='auto', performance_mode='turbo',
                )))[0][1]
                ref_img = list(renderer.render(art_path, dict(
                    width=240, height=240, ppi=72, quality=80, fit='auto', fit_policy=2,
                    format='jpg', scale=sc, engine_mode='auto', performance_mode='turbo',
                    _disable_clip_roi=True, _disable_prescale=True,
                )))[0][1]
                py_img = list(renderer.render(art_path, dict(
                    width=240, height=240, ppi=72, quality=80, fit='auto', fit_policy=2,
                    format='jpg', scale=sc, engine_mode='python',
                )))[0][1]
                try:
                    self.assertGreaterEqual(_psnr(opt_img, ref_img), 44.0)
                    self.assertGreaterEqual(_psnr(opt_img, py_img), 44.0)
                finally:
                    opt_img.close()
                    ref_img.close()
                    py_img.close()

    def test_resume_skip_loop_honors_stop_and_pause_without_scanning_or_rendering_remaining(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            manifest, src, out, settings = _make_sample_batch(root, count=12)

            # Complete all 12 products first, then remove the last 2 products' outputs
            # so resume has 10 completed products followed by 2 missing products.
            dest, initial_state = engine.batch(manifest, src, out, settings)
            self.assertEqual(initial_state['status'], '已完成')
            for idx in (10, 11):
                key = f'sku_{idx:02d}.png'
                for rel in initial_state['records'][key]['outputs']:
                    (dest / rel).unlink()

            # 1. Stop triggered after first skipped product in both workers=1 and multi-worker modes.
            for workers_arg in (1, None):
                with self.subTest(mode='stop', workers=workers_arg):
                    control = engine.Control()
                    reused_keys = []
                    hashed_paths = []
                    rendered_keys = []
                    real_sha256 = parallel_batch.sha256
                    real_prepare = parallel_batch.prepare_product

                    def on_product(key, record, *, reused=False, **kwargs):
                        reused_keys.append((key, reused))
                        if len(reused_keys) == 1:
                            control.stop.set()

                    def spy_sha256(path):
                        hashed_paths.append(Path(path).name)
                        return real_sha256(path)

                    def spy_prepare(renderer, source, *args, **kwargs):
                        rendered_keys.append(Path(source).name)
                        return real_prepare(renderer, source, *args, **kwargs)

                    with patch.object(parallel_batch, 'sha256', side_effect=spy_sha256), \
                            patch.object(parallel_batch, 'prepare_product', side_effect=spy_prepare):
                        _, state = engine.batch(
                            manifest, src, out, settings,
                            resume=dest, workers=workers_arg, control=control,
                            on_product=on_product,
                        )

                    self.assertEqual(state['status'], '已停止')
                    self.assertEqual(reused_keys, [('sku_00.png', True)])
                    self.assertEqual(len(hashed_paths), 1, f'Remaining completed products were hashed after stop: {hashed_paths}')
                    self.assertEqual(rendered_keys, [], 'Missing product must not be rendered after stop during skip scan')
                    for idx in (10, 11):
                        key = f'sku_{idx:02d}.png'
                        for rel in initial_state['records'][key]['outputs']:
                            self.assertFalse((dest / rel).exists(), f'Missing output {rel} should stay unrendered after stop')

            # 2. Pause triggered after first skipped product halts scanning & rendering until unpaused,
            #    then cleanly completes all remaining 11 products (9 skipped + 2 rendered) without loss.
            control = engine.Control()
            paused_at_first = threading.Event()
            reused_keys = []
            hashed_count = {'n': 0}
            rendered_keys = []
            real_sha256 = parallel_batch.sha256
            real_prepare = parallel_batch.prepare_product

            def on_product_pause(key, record, *, reused=False, **kwargs):
                reused_keys.append((key, reused))
                if reused and len(reused_keys) == 1:
                    control.paused.set()
                    paused_at_first.set()

            def spy_sha256_pause(path):
                hashed_count['n'] += 1
                return real_sha256(path)

            def spy_prepare_pause(renderer, source, *args, **kwargs):
                rendered_keys.append(Path(source).name)
                return real_prepare(renderer, source, *args, **kwargs)

            result_holder = {}

            def run_resumed():
                with patch.object(parallel_batch, 'sha256', side_effect=spy_sha256_pause), \
                        patch.object(parallel_batch, 'prepare_product', side_effect=spy_prepare_pause):
                    _, result_holder['state'] = engine.batch(
                        manifest, src, out, settings,
                        resume=dest, control=control, on_product=on_product_pause,
                    )

            worker = threading.Thread(target=run_resumed, daemon=True)
            worker.start()
            self.assertTrue(paused_at_first.wait(5.0), 'Batch did not pause after first skipped product')
            time.sleep(0.2)
            # While paused, no additional completed products are hashed/reported and no missing products render.
            self.assertEqual(reused_keys, [('sku_00.png', True)])
            self.assertEqual(hashed_count['n'], 1)
            self.assertEqual(rendered_keys, [])

            control.paused.clear()
            worker.join(timeout=15.0)
            self.assertFalse(worker.is_alive(), 'Resumed batch did not finish after unpausing')
            self.assertEqual(result_holder['state']['status'], '已完成')
            self.assertEqual(len(reused_keys), 12)
            self.assertEqual(sum(1 for _, reused in reused_keys if reused), 10)
            self.assertEqual(sorted(rendered_keys), ['sku_10.png', 'sku_11.png'])


if __name__ == '__main__':
    unittest.main()

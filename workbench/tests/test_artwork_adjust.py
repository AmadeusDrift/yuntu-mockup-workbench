import copy
import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image
import artwork_adjust
import artwork_adjust_service
import engine
from service import Service


class ArtworkAdjustTests(unittest.TestCase):
    def test_cutout_preserves_enclosed_white_and_removes_connected_background(self):
        with Image.new('RGBA', (20, 20), 'white') as source:
            source.paste('red', (3, 4, 17, 16))
            source.paste('white', (7, 7, 13, 13))
            source.putpixel((3, 4), (255, 255, 255, 255))
            before = source.tobytes()
            result, info = artwork_adjust.process_image(source, dict(trim='cutout'))
            with result:
                self.assertEqual(result.size, (14, 12))
                self.assertEqual(result.getpixel((0, 0))[3], 0)
                self.assertEqual(result.getpixel((5, 5)), (255, 255, 255, 255))
                self.assertEqual(result.getchannel('A').getbbox(), (0, 0, 14, 12))
            self.assertEqual(source.tobytes(), before)

    def test_tight_box_fits_without_padding_or_distortion(self):
        with Image.new('RGBA', (200, 100), 'red') as source:
            result, _ = artwork_adjust.process_image(source, dict(size_mode='box', width=100, height=100, fit='tight'))
            with result:
                self.assertEqual(result.size, (100, 50))
                self.assertEqual(result.getchannel('A').getbbox(), (0, 0, 100, 50))

    def test_cutout_all_white_has_no_print(self):
        with Image.new('RGBA', (20, 20), 'white') as source:
            with self.assertRaisesRegex(ValueError, '没有'):
                artwork_adjust.process_image(source, dict(trim='cutout'))

    def setUp(self):
        self.adjust = artwork_adjust

    def test_default_transparent_crop_retains_semitransparent_edge_and_original(self):
        with Image.new('RGBA', (10, 8)) as source:
            source.paste((20, 80, 180, 255), (2, 2, 8, 6))
            source.putpixel((2, 2), (40, 90, 140, 1))
            before = source.tobytes()
            result, info = self.adjust.process_image(source, {})
            with result:
                self.assertEqual(result.size, (6, 4))
                self.assertEqual(result.getpixel((0, 0)), (40, 90, 140, 1))
                self.assertEqual(info['source_size'], [10, 8])
                self.assertEqual(info['cropped_size'], [6, 4])
                self.assertEqual(info['output_size'], [6, 4])
            self.assertEqual(source.tobytes(), before)
        settings = self.adjust.settings_checked({})
        self.assertEqual((settings['format'], settings['ppi'], settings['sharpen']), ('png', 300, 0))
        self.assertEqual(settings['naming'], dict(folder='{name}', image='{name}', start=1))
        self.assertEqual((settings['input_layout'], settings['input_exclude']), ('flat', []))

    def test_padding_adds_transparent_source_pixels_before_requested_size(self):
        with Image.new('RGBA', (2, 2), (70, 90, 110, 128)) as source:
            result, info = self.adjust.process_image(source, dict(padding=2))
            with result:
                self.assertEqual(result.size, (6, 6))
                self.assertEqual(result.getpixel((0, 0))[3], 0)
                self.assertEqual(result.getpixel((2, 2)), source.getpixel((0, 0)))
                self.assertEqual(info['padded_size'], [6, 6])
            result, _ = self.adjust.process_image(source, dict(padding=2, size_mode='width', width=12))
            with result:
                self.assertEqual(result.size, (12, 12))

    def test_none_retains_margins_and_white_crop_preserves_white_subject(self):
        with Image.new('RGBA', (20, 20), 'white') as source:
            source.paste('red', (3, 4, 17, 16))
            source.paste('white', (7, 7, 13, 13))
            result, info = self.adjust.process_image(source, dict(trim='white'))
            with result:
                self.assertEqual(result.size, (14, 12))
                self.assertEqual(result.getpixel((6, 6)), (255, 255, 255, 255))
                self.assertEqual(result.getchannel('A').getextrema(), (255, 255))
                self.assertEqual(info['cropped_size'], [14, 12])
            result, _ = self.adjust.process_image(source, dict(trim='none'))
            with result:
                self.assertEqual(result.tobytes(), source.tobytes())
        with Image.new('RGBA', (7, 9), 'white') as source:
            result, _ = self.adjust.process_image(source, dict(trim='white'))
            with result:
                self.assertEqual(result.size, source.size)
                self.assertEqual(result.tobytes(), source.tobytes())

    def test_white_crop_trims_each_edge_when_art_touches_corner(self):
        for bounds in ((0, 0, 12, 8), (0, 0, 20, 8), (0, 4, 12, 20), (8, 0, 20, 20)):
            with self.subTest(bounds=bounds), Image.new('RGBA', (20, 20), 'white') as source:
                source.paste((200, 30, 90, 255), bounds)
                x, y = (bounds[0] + bounds[2]) // 2, (bounds[1] + bounds[3]) // 2
                source.putpixel((x, y), (255, 255, 255, 255))
                source.putpixel((x - 1, y), (40, 80, 160, 73))
                source.putpixel((x + 1, y), (10, 50, 90, 0))
                original = source.tobytes()
                result, info = self.adjust.process_image(source, dict(trim='white'))
                with result, source.crop(bounds) as expected:
                    self.assertEqual(result.size, expected.size)
                    self.assertEqual(result.tobytes(), expected.tobytes())
                    self.assertEqual(info['cropped_size'], list(expected.size))
                self.assertEqual(source.tobytes(), original)

    def test_white_crop_ignores_hidden_color_and_combines_tiled_bounds(self):
        with Image.new('RGBA', (32, 520), 'white') as source:
            bounds = (3, 254, 28, 514)
            source.paste((90, 140, 200, 180), bounds)
            source.putpixel((31, 519), (20, 30, 40, 0))
            source.putpixel((10, 300), (255, 255, 255, 255))
            result, _ = self.adjust.process_image(source, dict(trim='white'))
            with result, source.crop(bounds) as expected:
                self.assertEqual(result.size, (25, 260))
                self.assertEqual(result.tobytes(), expected.tobytes())

    def test_physical_width_and_height_preserve_aspect_and_use_ppi(self):
        with Image.new('RGBA', (80, 40), 'red') as source:
            for settings, expected in [
                (dict(size_mode='width', width=2.54, unit='cm', ppi=300), (300, 150)),
                (dict(size_mode='height', height=25.4, unit='mm', ppi=300), (600, 300)),
                (dict(size_mode='width', width=150, unit='px', height=999), (150, 75)),
            ]:
                with self.subTest(settings=settings):
                    result, _ = self.adjust.process_image(source, settings)
                    with result:
                        self.assertEqual(result.size, expected)

    def test_box_contain_cover_and_explicit_stretch(self):
        with Image.new('RGBA', (200, 100), 'red') as source:
            source.paste('blue', (50, 0, 150, 100))
            settings = dict(size_mode='box', width=100, height=100)
            result, _ = self.adjust.process_image(source, dict(settings, fit='contain'))
            with result:
                self.assertEqual(result.size, (100, 100))
                self.assertEqual(result.getpixel((50, 0))[3], 0)
                self.assertEqual(result.getpixel((0, 50)), (255, 0, 0, 255))
            result, _ = self.adjust.process_image(source, dict(settings, fit='cover'))
            with result:
                self.assertEqual(result.getpixel((50, 0)), (0, 0, 255, 255))
                self.assertEqual(result.getchannel('A').getextrema(), (255, 255))
            result, _ = self.adjust.process_image(source, dict(settings, fit='stretch'))
            with result:
                self.assertEqual(result.getpixel((0, 0)), (255, 0, 0, 255))
                self.assertEqual(result.getpixel((50, 0)), (0, 0, 255, 255))

    def test_tiny_contain_canvas_accepts_extreme_source_aspect(self):
        with Image.new('RGBA', (8192, 1), 'red') as source:
            result, _ = self.adjust.process_image(source, dict(size_mode='box', width=1, height=1))
            with result:
                self.assertEqual(result.size, (1, 1))
                self.assertEqual(result.getpixel((0, 0)), (255, 0, 0, 255))

    def test_sharpen_changes_color_without_changing_alpha(self):
        with Image.new('RGBA', (9, 7), (80, 80, 80, 80)) as source:
            source.paste((150, 130, 120, 170), (3, 1, 6, 6))
            plain, _ = self.adjust.process_image(source, dict(trim='none'))
            sharp, _ = self.adjust.process_image(source, dict(trim='none', sharpen=80))
            with plain, sharp:
                self.assertEqual(plain.getchannel('A').tobytes(), sharp.getchannel('A').tobytes())
                self.assertNotEqual(plain.convert('RGB').tobytes(), sharp.convert('RGB').tobytes())

    def test_invalid_settings_and_output_limits_are_rejected(self):
        for settings in [dict(trim='remove'), dict(format='gif'), dict(fit='auto'), dict(unit='in'),
                         dict(size_mode='unknown'), dict(ppi=0), dict(ppi=2401), dict(ppi=True),
                         dict(quality=0), dict(sharpen=101), dict(sharpen=2.5), dict(padding=-1),
                         dict(width=float('nan')), dict(height=float('inf')), dict(width=True),
                         dict(size_mode='width', width=0), dict(size_mode='height', height=0),
                         dict(size_mode='box', width=20001, height=1),
                         dict(size_mode='box', width=15000, height=10000),
                         dict(size_mode='width', width=.01, unit='mm', ppi=1),
                         dict(naming=dict(folder='../{name}', image='{name}', start=1))]:
            with self.subTest(settings=settings), self.assertRaises(ValueError):
                self.adjust.settings_checked(settings)
        with Image.new('RGBA', (10, 10), 'red') as source:
            with self.assertRaisesRegex(ValueError, '20000|1 亿'):
                self.adjust.process_image(source, dict(padding=10000))
        with Image.new('RGBA', (20001, 1), 'red') as source:
            with self.assertRaisesRegex(ValueError, '20000|1 亿'):
                self.adjust.process_image(source, {})

    def test_fully_transparent_input_fails_in_every_trim_mode(self):
        with Image.new('RGBA', (10, 10)) as source:
            for trim in ('transparent', 'white', 'none'):
                with self.subTest(trim=trim), self.assertRaisesRegex(ValueError, '完全透明'):
                    self.adjust.process_image(source, dict(trim=trim))

    def test_loading_preserves_alpha_and_source_limit_precedes_decode(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / 'art.png'
            with Image.new('RGBA', (5, 5), 'red') as source:
                source.putpixel((0, 0), (255, 0, 0, 240))
                source.save(path)
            before = path.read_bytes()
            result, _ = self.adjust.process_file(path, dict(trim='none'))
            with result:
                self.assertEqual(result.getpixel((0, 0))[3], 240)
            self.assertEqual(path.read_bytes(), before)
            with Image.new('RGBA', (20001, 1), 'red') as source:
                source.save(path)
            with patch.object(engine, 'load_image', side_effect=AssertionError('must check size before decode')):
                with self.assertRaisesRegex(ValueError, '20000|1 亿'):
                    self.adjust.process_file(path, {})

    def test_real_batch_stops_checkpoints_resumes_and_keeps_sources(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td); source = root / 'input'; source.mkdir(); output = root / 'output'
            nested = source / 'nested'; nested.mkdir()
            files = [source / 'art1.png', nested / 'preview2.png', source / 'art3.png']
            for path in files:
                with Image.new('RGBA', (6, 4), (40, 90, 140, 128)) as image:
                    image.save(path)
            originals = {path: path.read_bytes() for path in files}
            manifest = self.adjust.ensure_manifest(root)
            control = engine.Control()
            def stop_after_first(n, total, name, status, dest):
                if n == 1:
                    control.stop.set()
            dest, state = self.adjust.batch(manifest, source, output, {}, control=control,
                                            progress=stop_after_first, workers=1)
            self.assertTrue(dest.name.startswith('印花调整_'))
            self.assertEqual(state['status'], '已停止')
            self.assertEqual(len(state['records']), 1)
            checkpoint = json.loads((dest / '运行状态.json').read_text(encoding='utf-8'))
            self.assertEqual(checkpoint['identity']['settings']['input_exclude'], [])
            first = dest / next(iter(state['records'].values()))['outputs'][0]
            first_stamp = first.stat().st_mtime_ns
            dest2, resumed = self.adjust.batch(manifest, source, output, {}, resume=dest, workers=1)
            self.assertEqual(dest2, dest)
            self.assertEqual(resumed['status'], '已完成')
            self.assertEqual(len(resumed['records']), 3)
            self.assertEqual(first.stat().st_mtime_ns, first_stamp)
            self.assertTrue((dest / 'preview2' / 'preview2.png').is_file())
            for record in resumed['records'].values():
                self.assertEqual(record['status'], '成功')
                with Image.open(dest / record['outputs'][0]) as image:
                    self.assertEqual(image.size, (6, 4))
                    self.assertEqual(image.getpixel((0, 0))[3], 128)
                    self.assertAlmostEqual(image.info['dpi'][0], 300, places=1)
            self.assertTrue(all(path.read_bytes() == before for path, before in originals.items()))
            with self.assertRaisesRegex(ValueError, '不能继续'):
                self.adjust.batch(manifest, source, output, dict(ppi=72), resume=dest)

    def test_real_batch_jpeg_composites_alpha_and_custom_naming(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td); source = root / 'input'; source.mkdir()
            with Image.new('RGBA', (8, 8), (255, 0, 0, 128)) as image:
                image.save(source / 'art.png')
            settings = dict(format='jpg', naming=dict(folder='{index:03}', image='{folder}_{name}', start=4))
            dest, state = self.adjust.batch(self.adjust.ensure_manifest(root), source, root / 'output', settings)
            self.assertEqual(state['records']['art.png']['status'], '成功')
            with Image.open(dest / '004' / '004_art.jpg') as image:
                self.assertEqual(image.mode, 'RGB')
                self.assertAlmostEqual(image.getpixel((3, 3))[1], 127, delta=2)

    def test_paused_batch_saves_checkpoint_then_resumes_processing(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td); source = root / 'input'; source.mkdir()
            with Image.new('RGBA', (4, 4), 'red') as image:
                image.save(source / 'print.png')
            control = engine.Control(); control.paused.set()
            ready = threading.Event(); result = {}; failures = []
            def progress(n, total, name, status, dest):
                result['dest'] = Path(dest)
                if n == 0:
                    ready.set()
            def run():
                try:
                    result['completed'] = self.adjust.batch(self.adjust.ensure_manifest(root), source,
                        root / 'out', {}, control=control, progress=progress, workers=1)
                except BaseException as exc:
                    failures.append(exc); ready.set()
            worker = threading.Thread(target=run)
            worker.start()
            try:
                self.assertTrue(ready.wait(3), 'Batch never reached its initial checkpoint')
                self.assertEqual(failures, [])
                self.assertTrue(worker.is_alive())
                self.assertTrue((result['dest'] / '运行状态.json').is_file())
                self.assertEqual(list(result['dest'].glob('*/*.png')), [])
            finally:
                control.paused.clear()
                worker.join(5)
                if worker.is_alive():
                    control.stop.set(); worker.join(2)
            self.assertFalse(worker.is_alive())
            self.assertEqual(failures, [])
            self.assertEqual(result['completed'][1]['records']['print.png']['status'], '成功')


class ArtworkAdjustServiceTests(unittest.TestCase):
    def setUp(self):
        self.adapter = artwork_adjust_service

    def wait_task(self, service):
        deadline = time.monotonic() + 10
        while service.task['status'] in ('running', 'paused', 'stopping') and time.monotonic() < deadline:
            time.sleep(.01)
        self.assertEqual(service.task['status'], 'done', service.task.get('error'))

    def test_preferences_are_separate_and_survive_reload(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td); source = root / 'input'; source.mkdir()
            app = Service(root / 'data'); before = copy.deepcopy(app.preferences)
            app.adjust_preferences = self.adapter.load_preferences(app)
            self.adapter.save_preferences(app, dict(input=str(source), output=str(root / 'out'),
                                                       settings=dict(ppi=600, size_mode='width', width=100)))
            self.assertEqual(app.preferences, before)
            loaded = self.adapter.load_preferences(Service(root / 'data'))
            self.assertEqual(loaded['settings']['ppi'], 600)
            self.assertEqual(loaded['settings']['width'], 100)
            self.assertEqual(loaded['settings']['format'], 'png')
            self.assertTrue((app.root / 'adjust-preferences.json').is_file())

    def test_stale_batch_paths_do_not_block_explicit_single_preview_or_export(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td); source = root / 'single.png'; stale = root / 'removed-input'
            output = stale / 'exports'
            with Image.new('RGBA', (12, 8), (90, 130, 180, 127)) as image:
                image.save(source)
            before = source.read_bytes(); app = Service(root / 'data')
            self.adapter.save_preferences(app, dict(input=str(stale), output=str(output),
                preview_source=str(source), settings=dict(trim='none'), limit=2))
            self.assertFalse(stale.exists(), 'Saving preferences must not create an unused path')
            loaded = self.adapter.load_preferences(app)
            self.assertEqual(loaded['input'], str(stale))
            self.assertEqual(loaded['output'], str(output))
            with self.assertRaisesRegex(ValueError, '存在的印花文件夹'):
                self.adapter.batch(app, stale, output, {})
            self.adapter.preview(app, source, loaded['settings'])
            self.wait_task(app)
            self.assertEqual(app.task['adjust_preview']['output_size'], [12, 8])
            self.adapter.export_single(app, source, output, loaded['settings'])
            self.wait_task(app)
            exported = Path(app.task['results'][0]) / 'single.png'
            self.assertTrue(exported.is_file())
            self.assertEqual(source.read_bytes(), before)
            # The single export created the old folder; it still must not make
            # the overlapping paths valid for a subsequent recursive batch.
            with Image.new('RGBA', (2, 2), 'red') as image:
                image.save(stale / 'batch.png')
            with self.assertRaisesRegex(ValueError, '分开|重叠'):
                self.adapter.batch(app, stale, output, {})

    def test_unused_preview_and_output_paths_can_be_saved_but_used_paths_are_checked(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td); source = root / 'single.png'
            with Image.new('RGBA', (4, 4), 'red') as image:
                image.save(source)
            app = Service(root / 'data'); unavailable = root / 'missing.png'
            invalid_output = root / 'CON'
            self.adapter.save_preferences(app, dict(preview_source=str(unavailable), output=str(invalid_output)))
            self.assertEqual(app.adjust_preferences['preview_source'], str(unavailable))
            with self.assertRaisesRegex(ValueError, '支持的印花图片'):
                self.adapter.preview(app, unavailable, {})
            with self.assertRaisesRegex(ValueError, '名称无效'):
                self.adapter.export_single(app, source, invalid_output, {})
            self.assertEqual(app.task['status'], 'idle')

    def test_transparent_source_errors_release_task_and_leave_no_export(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td); source = root / 'empty.png'; output = root / 'output'
            with Image.new('RGBA', (5, 5)) as image:
                image.save(source)
            original = source.read_bytes(); app = Service(root / 'data')
            for run in (lambda: self.adapter.preview(app, source, {}),
                        lambda: self.adapter.export_single(app, source, output, {})):
                run()
                deadline = time.monotonic() + 5
                while app.task['status'] in ('running', 'paused', 'stopping') and time.monotonic() < deadline:
                    time.sleep(.01)
                self.assertEqual(app.task['status'], 'failed')
                self.assertIn('完全透明', app.task['error'])
                self.assertIsNone(app.control)
            self.assertEqual(list((app.root / 'artworks' / 'adjust').glob('*.png')), [])
            self.assertFalse(output.exists())
            self.assertEqual(source.read_bytes(), original)
            source.rename(root / 'unlocked.png')

    def test_preview_has_own_result_full_metadata_and_jpeg_white_thumbnail(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td); source = root / 'art.png'
            with Image.new('RGBA', (20, 10), (30, 80, 180, 255)) as image:
                image.save(source)
            app = Service(root / 'data'); app.task['preview'] = [{'name': 'existing'}]
            self.adapter.preview(app, source, dict(size_mode='box', width=2000, height=2000, format='jpg'))
            self.wait_task(app)
            result = app.task['adjust_preview']
            self.assertEqual(app.task['kind'], 'adjust_preview')
            self.assertEqual(app.task['preview'], [{'name': 'existing'}])
            self.assertEqual(result['output_size'], [2000, 2000])
            self.assertEqual((result['width'], result['height'], result['ppi']), (2000, 2000, 300))
            self.assertEqual(result['source_size'], [20, 10])
            self.assertEqual(Path(result['source']), source)
            for key in ('url', 'original_url'):
                self.assertTrue(result[key].startswith('/media/artworks/adjust/'))
                with Image.open(app.root / result[key].removeprefix('/media/')) as thumbnail:
                    self.assertLessEqual(max(thumbnail.size), 1600)
                    if key == 'url':
                        self.assertEqual(thumbnail.convert('RGB').getpixel((0, 0)), (255, 255, 255))

    def test_batch_history_can_resume_without_templates_and_preferences_do_not_leak(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td); source = root / 'input'; source.mkdir()
            with Image.new('RGBA', (12, 6), 'blue') as image:
                image.save(source / 'print.png')
            app = Service(root / 'data'); before = copy.deepcopy(app.preferences)
            self.adapter.batch(app, source, root / 'output', dict(padding=2))
            self.wait_task(app)
            self.assertEqual(app.task['kind'], 'adjust_batch')
            self.assertEqual(len(app.history), 1)
            entry = app.history[0]
            self.assertEqual(entry['kind'], 'adjust_batch')
            self.assertEqual(entry['template_ids'], [])
            self.assertEqual(entry['counts'], dict(success=1, failed=0))
            self.assertEqual(app.preferences, before)
            target = Path(entry['path']) / 'print' / 'print.png'; stamp = target.stat().st_mtime_ns
            self.adapter.resume(app, entry['path'])
            self.wait_task(app)
            self.assertEqual(target.stat().st_mtime_ns, stamp)
            self.assertEqual(len(app.history), 1)

    def test_overlapping_batch_paths_fail_before_creating_output(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td); source = root / 'input'; source.mkdir()
            with Image.new('RGBA', (2, 2), 'red') as image:
                image.save(source / 'print.png')
            app = Service(root / 'data')
            for output in (source, source / 'new-output', root):
                with self.subTest(output=output), self.assertRaisesRegex(ValueError, '分开|重叠'):
                    self.adapter.batch(app, source, output, {})
            self.assertFalse((source / 'new-output').exists())
            self.assertEqual(app.task['status'], 'idle')

    def test_single_export_needs_no_template_or_input_folder_and_never_overwrites(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td); source = root / 'art.png'
            with Image.new('RGBA', (10, 5), (200, 30, 90, 128)) as image:
                image.save(source)
            before = source.read_bytes(); app = Service(root / 'data')
            self.adapter.export_single(app, source, root / 'output', dict(size_mode='width', width=20))
            self.wait_task(app)
            self.assertEqual(app.task['kind'], 'adjust_export')
            destination = Path(app.task['results'][0])
            self.assertTrue(destination.name.startswith('印花调整_'))
            with Image.open(destination / 'art.png') as image:
                self.assertEqual(image.size, (20, 10))
                self.assertAlmostEqual(image.info['dpi'][0], 300, places=1)
            self.assertEqual(source.read_bytes(), before)
            self.assertEqual(app.history, [])


if __name__ == '__main__':
    unittest.main()

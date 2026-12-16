"""Focused unit tests for M1 headless compatibility upgrades."""
import ctypes
import json
import os
import shutil
import sqlite3
import tempfile
import threading
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import MagicMock, patch

from PIL import Image

import batch_contract
import catalog
import engine
import mcp_tools
import parallel_batch
import rust_engine
from automation_api import dispatch
from nas_spool import Ledger
from service import Service


class NativeLibraryCrossPlatformTests(unittest.TestCase):
    def setUp(self):
        saved = (
            rust_engine._LOAD_ATTEMPTED,
            rust_engine._LIB,
            rust_engine._ENGINE_INFO_CACHE,
            rust_engine._KERNEL32,
        )

        def restore():
            (
                rust_engine._LOAD_ATTEMPTED,
                rust_engine._LIB,
                rust_engine._ENGINE_INFO_CACHE,
                rust_engine._KERNEL32,
            ) = saved

        self.addCleanup(restore)

    def _reset_loader(self):
        rust_engine._LOAD_ATTEMPTED = False
        rust_engine._LIB = None
        rust_engine._ENGINE_INFO_CACHE = None

    def test_default_library_filename_by_platform(self):
        self.assertEqual(rust_engine._default_library_filename('win32'), 'htc_native_core.dll')
        self.assertEqual(rust_engine._default_library_filename('cygwin'), 'htc_native_core.dll')
        self.assertEqual(rust_engine._default_library_filename('msys'), 'htc_native_core.dll')
        self.assertEqual(rust_engine._default_library_filename('darwin'), 'libhtc_native_core.dylib')
        self.assertEqual(rust_engine._default_library_filename('linux'), 'libhtc_native_core.so')
        self.assertEqual(rust_engine._default_library_filename('freebsd14'), 'libhtc_native_core.so')

    def test_env_override_takes_priority_and_trims_whitespace(self):
        with patch.dict(os.environ, {'HTC_NATIVE_CORE_PATH': '  /opt/htc/libhtc_native_core.so  '}, clear=False):
            path, from_env = rust_engine._resolve_library_path()
        self.assertTrue(from_env)
        self.assertEqual(path, Path('/opt/htc/libhtc_native_core.so'))

        with patch.dict(os.environ, {'HTC_NATIVE_CORE_PATH': '   '}, clear=False), \
                patch.object(rust_engine.sys, 'platform', 'linux'):
            path, from_env = rust_engine._resolve_library_path()
        self.assertFalse(from_env)
        self.assertEqual(path, rust_engine._NATIVE_DIR / 'libhtc_native_core.so')

    def test_missing_env_override_logs_warning_and_falls_back_to_python(self):
        self._reset_loader()
        missing = Path(tempfile.gettempdir()) / 'nonexistent_htc_native_core_m1.so'
        with patch.dict(os.environ, {'HTC_NATIVE_CORE_PATH': f'  {missing}  '}, clear=False):
            with self.assertLogs(rust_engine._LOGGER, level='WARNING') as captured:
                self.assertFalse(rust_engine.is_available())
            self.assertEqual(rust_engine.engine_info()['active'], 'python')
            self.assertTrue(any('HTC_NATIVE_CORE_PATH' in msg and str(missing) in msg for msg in captured.output))

    def test_permission_error_on_env_override_logs_warning_and_keeps_service_startable(self):
        self._reset_loader()
        restricted = Path(tempfile.gettempdir()) / 'restricted_htc_native_core.so'
        orig_is_file = Path.is_file

        def deny_target(path_self):
            if str(path_self) == str(restricted):
                raise PermissionError('simulated access denied')
            return orig_is_file(path_self)

        with tempfile.TemporaryDirectory() as td, \
                patch.dict(os.environ, {'HTC_NATIVE_CORE_PATH': str(restricted)}, clear=False), \
                patch.object(Path, 'is_file', deny_target):
            with self.assertLogs(rust_engine._LOGGER, level='WARNING') as captured:
                app = Service(Path(td) / 'data')
                self.addCleanup(app.close)
            self.assertFalse(rust_engine.is_available())
            self.assertEqual(app.progress_state()['renderEngine']['active'], 'python')
            self.assertTrue(any(str(restricted) in msg and 'access denied' in msg for msg in captured.output))

    def test_empty_engine_info_logs_warning_and_falls_back_to_python(self):
        self._reset_loader()
        with tempfile.TemporaryDirectory() as td:
            fake_lib = Path(td) / 'fake_native.so'
            fake_lib.write_bytes(b'stub')
            mock_cdll = MagicMock()
            mock_cdll.htc_engine_info.return_value = rust_engine._HtcBuffer(ptr=0, len=0, cap=0)
            with patch.dict(os.environ, {'HTC_NATIVE_CORE_PATH': str(fake_lib)}, clear=False), \
                    patch.object(ctypes, 'CDLL', return_value=mock_cdll):
                with self.assertLogs(rust_engine._LOGGER, level='WARNING') as captured:
                    self.assertFalse(rust_engine.is_available())
            self.assertTrue(any('empty engine info' in msg for msg in captured.output))
            mock_cdll.htc_free_buffer.assert_called_once()

    @unittest.skipUnless(
        (Path(__file__).resolve().parents[1] / 'native' / 'htc_native_core.dll').is_file() and os.name == 'nt',
        'Windows native DLL fixture required',
    )
    def test_valid_env_override_loads_native_library(self):
        self._reset_loader()
        real_dll = Path(__file__).resolve().parents[1] / 'native' / 'htc_native_core.dll'
        with patch.dict(os.environ, {'HTC_NATIVE_CORE_PATH': f' {real_dll} '}, clear=False):
            self.assertTrue(rust_engine.is_available())
            self.assertEqual(rust_engine.engine_info()['active'], 'rust')

    def test_non_windows_thread_priority_guards_do_not_call_windll(self):
        rust_engine._KERNEL32 = None
        with patch.object(rust_engine.sys, 'platform', 'linux'):
            self.assertIsNone(rust_engine._get_kernel32())
            self.assertIsNone(rust_engine.get_current_thread_priority())
            self.assertFalse(rust_engine.set_current_thread_below_normal())
            self.assertFalse(rust_engine.set_current_thread_normal())

    def test_parallel_batch_skips_win32_thread_initializer_on_linux(self):
        # Load the native library BEFORE simulating Linux so use_rust=True is actually exercised
        # and module-level loader caches are never poisoned with a Linux miss.
        native_ready = rust_engine.is_available()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src = root / 'input'
            out = root / 'out'
            cache = root / 'cache'
            for folder in (src, out, cache):
                folder.mkdir()
            Image.new('RGBA', (24, 24), (100, 150, 200, 255)).save(src / 'a.png')
            manifest = cache / 'template.json'
            engine.write_json(manifest, {
                'version': 5, 'workbench': True,
                'scenes': [{'name': '1', 'width': 24, 'height': 24, 'slots': 1,
                            'ops': [{'kind': 'slot', 'native_size': [24, 24],
                                     'quad': [[0, 0], [24, 0], [24, 24], [0, 24]]}]}],
            })
            settings = dict(width=0, height=0, ppi=72, quality=85, fit='stretch', format='jpg',
                            engine_mode='auto', performance_mode='balanced')
            seen = []
            orig_tpe = parallel_batch.ThreadPoolExecutor

            def spy_tpe(*args, **kwargs):
                seen.append((kwargs.get('max_workers'), kwargs.get('initializer')))
                return orig_tpe(*args, **kwargs)

            with patch.object(parallel_batch.sys, 'platform', 'linux'), \
                    patch.object(parallel_batch, 'ThreadPoolExecutor', spy_tpe):
                engine.batch(manifest, src, out, settings)
            expected_workers = parallel_batch.default_rust_workers('balanced') if native_ready else 2
            self.assertEqual(seen, [(expected_workers, None)])


class ContractCompatAndRetryTests(unittest.TestCase):
    def setUp(self):
        area = Path(__file__).resolve().parents[2] / '.analysis-temp'
        area.mkdir(exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=area)
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.service = Service(self.root / 'data')
        self.addCleanup(self.service.close)
        self.service.manifest = lambda template: self.compiled_for(template)
        self.identity = {'version': '1.5.0', 'instanceId': 'b' * 32}
        self.document = {
            'templates': [],
            'artworks': [],
            'export': {'mode': 'local', 'output': 'finished', 'format': 'png'},
        }
        self.add_template('shirt', [('details', 4), ('hero', 1)])
        self.add_template('frame', [('hero', 1)])
        self.manifest = self.root / 'batch.json'

    def add_template(self, template_id, mappings):
        path = self.root / f'{template_id}.psd'
        path.write_bytes(template_id.encode())
        signature = catalog.fingerprint(path)
        scene_ids = dict.fromkeys(sorted(scene for scene, _ in mappings))
        scenes = [dict(id=scene, name=scene, mode='replace', targets=['print'],
                       candidates=[dict(id='print')]) for scene in scene_ids]
        self.service.templates.append(dict(
            id=template_id, name=template_id, path=str(path),
            digest=signature['sha256'], signature=signature, scenes=scenes,
        ))
        self.document['templates'].append(dict(
            template_id=template_id, sha256=signature['sha256'],
            scenes=[dict(scene_id=scene, slot=slot) for scene, slot in mappings],
        ))

    def add_artwork(self, folder, template, sku, color, **extra):
        path = self.root / folder / 'same.png'
        path.parent.mkdir(parents=True, exist_ok=True)
        Image.new('RGB', (20, 20), color).save(path)
        entry = dict(
            path=f'{folder}/same.png',
            template_id=template,
            sku=sku,
            sha256=catalog.fingerprint(path)['sha256'],
        )
        entry.update(extra)
        self.document['artworks'].append(entry)
        return path

    def compiled_for(self, template):
        path = self.service.cache.root / (template['id'] * 64)[:64] / 'template.json'
        path.parent.mkdir(exist_ok=True)
        Image.new('RGBA', (20, 20), 'gray').save(path.parent / 'lid.png')
        pages = []
        for scene in template['scenes']:
            if scene['mode'] == 'skip':
                continue
            slot = dict(kind='slot', native_size=[20, 20], quad=[[0, 0], [20, 0], [20, 20], [0, 20]], opacity=255)
            pages.append(dict(name=scene['id'], width=20, height=20, slots=1,
                              ops=[dict(kind='static', asset='lid.png'), dict(slot, blend='multiply')]))
        path.write_text(json.dumps(dict(version=4, workbench=True, scenes=pages)), encoding='utf-8')
        return path

    def plan(self):
        self.manifest.write_text(json.dumps(self.document), encoding='utf-8')
        return batch_contract.plan_batch(self.service, self.manifest)

    def until(self, predicate):
        deadline = time.monotonic() + 12
        while time.monotonic() < deadline:
            value = predicate()
            if value:
                return value
            time.sleep(.025)
        self.fail(f'Timed out. Queue={self.service.queue.summary()} task={self.service.task}')

    def _job(self, batch_id):
        return next(j for j in self.service.queue.jobs if j['id'] == batch_id)

    def test_artwork_and_variant_id_passthrough_and_omission_compatibility(self):
        self.add_artwork('first', 'shirt', 'sku-01', 'red')
        self.add_artwork('second', 'frame', 'sku-02', 'blue')
        plan_omitted = self.plan()

        self.document['artworks'][0]['artwork_id'] = None
        self.document['artworks'][0]['variant_id'] = None
        plan_none = self.plan()
        self.assertEqual(plan_omitted['plan_id'], plan_none['plan_id'])
        for ex in plan_omitted['examples']:
            self.assertNotIn('artwork_id', ex)
            self.assertNotIn('variant_id', ex)

        for bad in ('', '   ', 123, True, ['x'], {'k': 'v'}):
            with self.subTest(bad=bad):
                self.document['artworks'][0]['artwork_id'] = bad
                with self.assertRaisesRegex(ValueError, 'artwork_id'):
                    self.plan()
                self.document['artworks'][0]['artwork_id'] = None
                self.document['artworks'][0]['variant_id'] = bad
                with self.assertRaisesRegex(ValueError, 'variant_id'):
                    self.plan()
                self.document['artworks'][0]['variant_id'] = None

        self.document['artworks'][0].update(artwork_id='art-001', variant_id='var-001')
        self.document['artworks'][1].update(artwork_id='art-002')
        self.document['artworks'][1].pop('variant_id', None)
        plan_with_ids = self.plan()
        self.assertNotEqual(plan_with_ids['plan_id'], plan_omitted['plan_id'])
        self.assertEqual(plan_with_ids['examples'][0]['artwork_id'], 'art-001')
        self.assertEqual(plan_with_ids['examples'][0]['variant_id'], 'var-001')
        self.assertEqual(plan_with_ids['examples'][2]['artwork_id'], 'art-002')
        self.assertNotIn('variant_id', plan_with_ids['examples'][2])

        batch_id = batch_contract.submit_batch(self.service, plan_with_ids['plan_id'], 'passthrough-req')['batch_id']
        self.until(lambda: self._job(batch_id)['status'] == 'done')
        detail = batch_contract.get_batch(self.service, batch_id)
        self.assertTrue(detail['ready_to_fill'])
        manifest_data = json.loads(Path(detail['manifest_path']).read_text(encoding='utf-8'))
        for source_rows in (detail['results'], manifest_data['results']):
            by_sku = {}
            for row in source_rows:
                by_sku.setdefault(row['sku'], []).append(row)
            for row in by_sku['sku-01']:
                self.assertEqual(row['artwork_id'], 'art-001')
                self.assertEqual(row['variant_id'], 'var-001')
            for row in by_sku['sku-02']:
                self.assertEqual(row['artwork_id'], 'art-002')
                self.assertNotIn('variant_id', row)
        paged = batch_contract.get_batch(self.service, batch_id, offset=1, limit=2)
        self.assertEqual(paged['results'], detail['results'][1:3])

    def test_skip_excel_export_validation_and_cloud_delivery_without_xlsx(self):
        self.add_artwork('first', 'shirt', 'sku-01', 'red', artwork_id='art-c1', variant_id='var-c1')
        self.add_artwork('second', 'frame', 'sku-02', 'blue', artwork_id='art-c2', variant_id='var-c2')
        self.document['export'].update(mode='cloud', format='jpg')

        for bad in ('true', 1, 0, None, []):
            with self.subTest(bad=bad):
                self.document['export']['skip_excel_export'] = bad
                with self.assertRaisesRegex(ValueError, 'skip_excel_export'):
                    self.plan()

        self.document['export'].pop('skip_excel_export')
        plan_default = self.plan()
        self.document['export']['skip_excel_export'] = False
        plan_false = self.plan()
        self.assertEqual(plan_default['plan_id'], plan_false['plan_id'])

        self.document['export']['skip_excel_export'] = True
        plan_skip = self.plan()
        self.assertNotEqual(plan_skip['plan_id'], plan_default['plan_id'])

        cloud = self.service.cloud
        with patch.object(cloud, 'retry_delays', ()), \
                patch.object(cloud, 'session', side_effect=ConnectionError('test offline')):
            batch_id = batch_contract.submit_batch(self.service, plan_skip['plan_id'], 'cloud-skip-xlsx')['batch_id']
            cloud_id = self._job(batch_id)['cloudId']
            self.until(lambda: self._job(batch_id)['status'] == 'done' and cloud.active is None)

        folder = cloud.root / cloud_id
        sealed = json.loads((folder / 'items.json').read_bytes())
        receipt = [
            dict(number=i, file=item['file'], sha256=item['sha256'],
                 fileId=f'skip-{i}', url=cloud.api + f'/img/skip-{i}')
            for i, item in enumerate(sealed, 1)
        ]
        (folder / 'urls.json').write_text(json.dumps(dict(exportId=cloud_id, rows=receipt)), encoding='utf-8')
        batch_contract.control_batch(self.service, batch_id, 'retry')
        self.until(lambda: cloud.jobs[cloud_id]['upload'] == 'ready')

        self.assertEqual(cloud.jobs[cloud_id].get('deliveryStage'), 'receipt')
        done = batch_contract.get_batch(self.service, batch_id)
        self.assertTrue(done['ready_to_fill'])
        self.assertEqual(done['complete_count'], 3)
        self.assertIsNone(done['workbook_path'])
        self.assertEqual(list((self.root / 'finished').rglob('*.xlsx')), [])
        self.assertEqual(list(folder.rglob('*.xlsx')), [])
        self.assertTrue((folder / 'urls.json').is_file())
        self.assertTrue(Path(done['manifest_path']).is_file())
        manifest_rows = json.loads(Path(done['manifest_path']).read_text(encoding='utf-8'))['results']
        self.assertEqual([r['url'] for r in manifest_rows], [r['url'] for r in receipt])
        self.assertEqual([r['artwork_id'] for r in manifest_rows], ['art-c1', 'art-c1', 'art-c2'])
        self.assertEqual([r['variant_id'] for r in manifest_rows], ['var-c1', 'var-c1', 'var-c2'])

        summary = batch_contract.get_batch(self.service, batch_id, summary_only=True)
        self.assertTrue(summary['ready_to_fill'])
        self.assertIsNone(summary['workbook_path'])
        self.assertEqual(summary['manifest_path'], done['manifest_path'])

        with self.assertRaisesRegex(ValueError, '跳过'):
            cloud.command(cloud_id, 'open')

        self.document['export']['output'] = 'finished_with_xlsx'
        self.document['export']['skip_excel_export'] = False
        plan_with_xlsx = self.plan()
        with patch.object(cloud, 'retry_delays', ()), \
                patch.object(cloud, 'session', side_effect=ConnectionError('test offline')):
            batch_xlsx = batch_contract.submit_batch(self.service, plan_with_xlsx['plan_id'], 'cloud-with-xlsx')['batch_id']
            cloud_id_xlsx = self._job(batch_xlsx)['cloudId']
            self.until(lambda: self._job(batch_xlsx)['status'] == 'done' and cloud.active is None)
        folder_xlsx = cloud.root / cloud_id_xlsx
        sealed_xlsx = json.loads((folder_xlsx / 'items.json').read_bytes())
        receipt_xlsx = [
            dict(number=i, file=item['file'], sha256=item['sha256'],
                 fileId=f'keep-{i}', url=cloud.api + f'/img/keep-{i}')
            for i, item in enumerate(sealed_xlsx, 1)
        ]
        (folder_xlsx / 'urls.json').write_text(json.dumps(dict(exportId=cloud_id_xlsx, rows=receipt_xlsx)), encoding='utf-8')
        batch_contract.control_batch(self.service, batch_xlsx, 'retry')
        self.until(lambda: cloud.jobs[cloud_id_xlsx]['upload'] == 'ready')
        done_xlsx = batch_contract.get_batch(self.service, batch_xlsx)
        self.assertTrue(done_xlsx['ready_to_fill'])
        self.assertIsNotNone(done_xlsx['workbook_path'])
        self.assertTrue(Path(done_xlsx['workbook_path']).is_file())

    def test_contract_local_retry_failed_reruns_only_failed_and_refreshes_results(self):
        self.add_artwork('first', 'shirt', 'sku-01', 'red', artwork_id='art-1', variant_id='var-1')
        self.add_artwork('second', 'shirt', 'sku-02', 'green', artwork_id='art-2', variant_id='var-2')
        self.add_artwork('third', 'frame', 'sku-03', 'blue', artwork_id='art-3', variant_id='var-3')
        plan = self.plan()
        real_prepare = parallel_batch.prepare_product

        def fail_second(renderer, source, *args, **kwargs):
            if source.parent.name == 'second':
                raise PermissionError('simulated transient failure on sku-02')
            return real_prepare(renderer, source, *args, **kwargs)

        with patch.object(parallel_batch, 'prepare_product', side_effect=fail_second):
            batch_id = batch_contract.submit_batch(self.service, plan['plan_id'], 'local-retry-failed')['batch_id']
            self.until(lambda: self._job(batch_id)['status'] == 'partial')

        partial = batch_contract.get_batch(self.service, batch_id)
        self.assertEqual((partial['status'], partial['complete_count'], partial['failed_count']), ('partial', 3, 2))
        self.assertFalse(partial['ready_to_fill'])
        succeeded_files = {
            Path(row['local_path']): (Path(row['local_path']).stat().st_mtime_ns, Path(row['local_path']).read_bytes())
            for row in partial['results'] if row['local_path']
        }
        self.assertEqual(len(succeeded_files), 3)
        (self.root / 'third' / 'same.png').unlink()

        rendered_sources = []
        opened_templates = []
        real_batch_manifest = self.service.batch_manifest

        def spy_prepare(renderer, source, *args, **kwargs):
            rendered_sources.append(source.parent.name)
            return real_prepare(renderer, source, *args, **kwargs)

        def spy_manifest(template, expected):
            opened_templates.append(template['id'])
            return real_batch_manifest(template, expected)

        with patch.object(parallel_batch, 'prepare_product', side_effect=spy_prepare), \
                patch.object(self.service, 'batch_manifest', side_effect=spy_manifest):
            reply = dispatch(self.service, 'control_batch', {'batch_id': batch_id, 'action': 'retry_failed'}, self.identity)
            self.assertTrue(reply['ok'])
            self.assertEqual(reply['status'], 'running')
            self.until(lambda: self._job(batch_id)['status'] == 'done')

        self.assertEqual(rendered_sources, ['second'])
        self.assertEqual(opened_templates, ['shirt', 'shirt'])
        for path, (mtime_ns, content) in succeeded_files.items():
            self.assertEqual(path.stat().st_mtime_ns, mtime_ns)
            self.assertEqual(path.read_bytes(), content)

        results_file = self.service.root / 'automation-batches' / batch_id / 'results.json'
        self.assertTrue(results_file.is_file())
        manifest_doc = json.loads(results_file.read_text(encoding='utf-8'))
        self.assertTrue(manifest_doc['ready_to_fill'])
        self.assertEqual(manifest_doc['message'], '')
        self.assertEqual((manifest_doc['complete_count'], manifest_doc['failed_count']), (5, 0))
        self.assertEqual(
            {(r['sku'], r['artwork_id'], r['variant_id'], r['error']) for r in manifest_doc['results']},
            {('sku-01', 'art-1', 'var-1', None), ('sku-02', 'art-2', 'var-2', None), ('sku-03', 'art-3', 'var-3', None)},
        )

        summary = batch_contract.get_batch(self.service, batch_id, summary_only=True)
        self.assertEqual((summary['status'], summary['complete_count'], summary['failed_count']), ('done', 5, 0))
        self.assertEqual(summary['manifest_path'], str(results_file))

        with self.assertRaisesRegex(ValueError, '没有可重跑'):
            batch_contract.control_batch(self.service, batch_id, 'retry_failed')
        with self.assertRaisesRegex(ValueError, '没有可重跑'):
            self.service.queue.command('retry_failed', batch_id)

    def test_contract_cloud_retry_failed_via_task_queue_reuses_ledger_and_refreshes_results(self):
        self.add_artwork('first', 'shirt', 'sku-01', 'red', artwork_id='art-k1', variant_id='var-k1')
        self.add_artwork('second', 'frame', 'sku-02', 'blue', artwork_id='art-k2', variant_id='var-k2')
        self.document['export'].update(mode='cloud', format='jpg', skip_excel_export=True)
        plan = self.plan()
        cloud = self.service.cloud
        real_prepare = parallel_batch.prepare_product
        orig_ledger_product = Ledger.product
        ledger_calls = []

        def spy_ledger(ledger, record, names, rows, **kwargs):
            ledger_calls.append(list(kwargs['numbers']))
            return orig_ledger_product(ledger, record, names, rows, **kwargs)

        def fail_frame(renderer, source, *args, **kwargs):
            if source.parent.name == 'second':
                raise PermissionError('transient failure on frame')
            return real_prepare(renderer, source, *args, **kwargs)

        with patch.object(cloud, 'schedule'), \
                patch.object(parallel_batch, 'prepare_product', side_effect=fail_frame), \
                patch.object(Ledger, 'product', spy_ledger):
            batch_id = batch_contract.submit_batch(self.service, plan['plan_id'], 'cloud-retry-failed')['batch_id']
            cloud_id = self._job(batch_id)['cloudId']
            self.until(lambda: self._job(batch_id)['status'] == 'failed' and self.service.control is None)

        self.assertEqual(cloud.jobs[cloud_id]['render'], 'interrupted')
        self.assertEqual(ledger_calls, [[1, 2]])
        folder = cloud.root / cloud_id
        self.assertFalse((folder / 'items.json').exists())

        retried_sources = []
        ledger_calls.clear()

        def spy_prepare(renderer, source, *args, **kwargs):
            retried_sources.append(source.parent.name)
            return real_prepare(renderer, source, *args, **kwargs)

        with patch.object(cloud, 'schedule'), \
                patch.object(parallel_batch, 'prepare_product', side_effect=spy_prepare), \
                patch.object(Ledger, 'product', spy_ledger):
            self.service.queue.command('retry_failed', batch_id)
            self.until(lambda: self._job(batch_id)['status'] == 'done' and self.service.control is None)

        self.assertEqual(retried_sources, ['second'])
        self.assertEqual(ledger_calls, [[3]])
        self.assertEqual(cloud.jobs[cloud_id]['render'], 'complete')
        sealed = json.loads((folder / 'items.json').read_bytes())
        self.assertEqual(len(sealed), 3)
        with closing(sqlite3.connect(folder / 'spool.sqlite3')) as db:
            self.assertEqual([row[0] for row in db.execute('SELECT number FROM files ORDER BY number')], [1, 2, 3])

        receipt = [
            dict(number=i, file=item['file'], sha256=item['sha256'],
                 fileId=f'rf-{i}', url=cloud.api + f'/img/rf-{i}')
            for i, item in enumerate(sealed, 1)
        ]
        (folder / 'urls.json').write_text(json.dumps(dict(exportId=cloud_id, rows=receipt)), encoding='utf-8')
        cloud.schedule(cloud_id)
        self.until(lambda: cloud.jobs[cloud_id]['upload'] == 'ready' and cloud.active is None)

        results_file = self.service.root / 'automation-batches' / batch_id / 'results.json'
        self.assertTrue(results_file.is_file())
        self.assertEqual(list((self.root / 'finished').rglob('*.xlsx')), [])
        manifest_doc = json.loads(results_file.read_text(encoding='utf-8'))
        self.assertTrue(manifest_doc['ready_to_fill'])
        self.assertIsNone(manifest_doc['workbook_path'])
        self.assertEqual([r['url'] for r in manifest_doc['results']], [r['url'] for r in receipt])
        self.assertEqual([r['artwork_id'] for r in manifest_doc['results']], ['art-k1', 'art-k1', 'art-k2'])
        self.assertEqual([r['variant_id'] for r in manifest_doc['results']], ['var-k1', 'var-k1', 'var-k2'])

    def test_p0_stop_with_inflight_success_then_retry_failed_completes_local(self):
        self.add_artwork('first', 'shirt', 'sku-01', 'red', artwork_id='art-s1', variant_id='var-s1')
        self.add_artwork('second', 'frame', 'sku-02', 'blue', artwork_id='art-s2', variant_id='var-s2')
        plan = self.plan()
        real_prepare = parallel_batch.prepare_product

        def fail_first_and_stop_during_second(renderer, source, *args, **kwargs):
            if source.parent.name == 'first':
                raise PermissionError('first template failed')
            if source.parent.name == 'second':
                # Trigger stop while the last template's in-flight product still finishes cleanly.
                self.service.control.stop.set()
            return real_prepare(renderer, source, *args, **kwargs)

        with patch.object(parallel_batch, 'prepare_product', side_effect=fail_first_and_stop_during_second):
            batch_id = batch_contract.submit_batch(self.service, plan['plan_id'], 'p0-stop-local')['batch_id']
            self.until(lambda: self._job(batch_id)['status'] == 'stopped' and self.service.control is None)

        frame_entry = next(h for h in self.service.history if h.get('queue_id') == batch_id and h['template_ids'] == ['frame'])
        self.assertEqual(frame_entry['status'], '已停止')
        self.assertEqual(frame_entry['counts'], {'success': 1, 'failed': 0})

        retried = []

        def spy_prepare(renderer, source, *args, **kwargs):
            retried.append(source.parent.name)
            return real_prepare(renderer, source, *args, **kwargs)

        with patch.object(parallel_batch, 'prepare_product', side_effect=spy_prepare):
            batch_contract.control_batch(self.service, batch_id, 'retry_failed')
            self.until(lambda: self._job(batch_id)['status'] == 'done' and self.service.control is None)

        self.assertEqual(retried, ['first'])
        done = batch_contract.get_batch(self.service, batch_id)
        self.assertTrue(done['ready_to_fill'])
        self.assertEqual((done['status'], done['complete_count'], done['failed_count']), ('done', 3, 0))
        results_file = self.service.root / 'automation-batches' / batch_id / 'results.json'
        self.assertTrue(results_file.is_file())
        self.assertEqual(len(json.loads(results_file.read_text(encoding='utf-8'))['results']), 3)

    def test_p0_stop_with_inflight_success_then_retry_failed_completes_cloud(self):
        self.add_artwork('first', 'shirt', 'sku-01', 'red', artwork_id='art-cs1', variant_id='var-cs1')
        self.add_artwork('second', 'frame', 'sku-02', 'blue', artwork_id='art-cs2', variant_id='var-cs2')
        self.document['export'].update(mode='cloud', format='jpg', skip_excel_export=True)
        plan = self.plan()
        cloud = self.service.cloud
        real_prepare = parallel_batch.prepare_product

        def fail_first_and_stop_during_second(renderer, source, *args, **kwargs):
            if source.parent.name == 'first':
                raise PermissionError('first template failed in cloud')
            if source.parent.name == 'second':
                self.service.control.stop.set()
            return real_prepare(renderer, source, *args, **kwargs)

        with patch.object(cloud, 'schedule'), \
                patch.object(parallel_batch, 'prepare_product', side_effect=fail_first_and_stop_during_second):
            batch_id = batch_contract.submit_batch(self.service, plan['plan_id'], 'p0-stop-cloud')['batch_id']
            cloud_id = self._job(batch_id)['cloudId']
            self.until(lambda: self._job(batch_id)['status'] in ('failed', 'stopped') and self.service.control is None)

        frame_entry = next(h for h in self.service.history if h.get('queue_id') == batch_id and h['template_ids'] == ['frame'])
        self.assertEqual(frame_entry['status'], '已停止')
        self.assertEqual(frame_entry['counts'], {'success': 1, 'failed': 0})

        retried = []

        def spy_prepare(renderer, source, *args, **kwargs):
            retried.append(source.parent.name)
            return real_prepare(renderer, source, *args, **kwargs)

        with patch.object(cloud, 'schedule'), \
                patch.object(parallel_batch, 'prepare_product', side_effect=spy_prepare):
            batch_contract.control_batch(self.service, batch_id, 'retry_failed')
            self.until(lambda: self._job(batch_id)['status'] == 'done' and self.service.control is None)

        self.assertEqual(retried, ['first'])
        folder = cloud.root / cloud_id
        sealed = json.loads((folder / 'items.json').read_bytes())
        receipt = [
            dict(number=i, file=item['file'], sha256=item['sha256'],
                 fileId=f'p0c-{i}', url=cloud.api + f'/img/p0c-{i}')
            for i, item in enumerate(sealed, 1)
        ]
        (folder / 'urls.json').write_text(json.dumps(dict(exportId=cloud_id, rows=receipt)), encoding='utf-8')
        cloud.schedule(cloud_id)
        self.until(lambda: cloud.jobs[cloud_id]['upload'] == 'ready' and cloud.active is None)

        results_file = self.service.root / 'automation-batches' / batch_id / 'results.json'
        self.assertTrue(results_file.is_file())
        done = batch_contract.get_batch(self.service, batch_id)
        self.assertEqual((done['status'], done['upload'], done['ready_to_fill']), ('done', 'ready', True))
        self.assertEqual([r['url'] for r in done['results']], [r['url'] for r in receipt])

    def test_p1_missing_deliverable_file_blocks_done_preserves_plan_and_recovers(self):
        self.add_artwork('first', 'shirt', 'sku-01', 'red', artwork_id='art-d1', variant_id='var-d1')
        self.add_artwork('second', 'frame', 'sku-02', 'blue', artwork_id='art-d2', variant_id='var-d2')
        plan = self.plan()
        real_prepare = parallel_batch.prepare_product

        def fail_first(renderer, source, *args, **kwargs):
            if source.parent.name == 'first':
                raise PermissionError('fail shirt first')
            return real_prepare(renderer, source, *args, **kwargs)

        with patch.object(parallel_batch, 'prepare_product', side_effect=fail_first):
            batch_id = batch_contract.submit_batch(self.service, plan['plan_id'], 'p1-missing-file')['batch_id']
            self.until(lambda: self._job(batch_id)['status'] == 'partial' and self.service.control is None)

        partial = batch_contract.get_batch(self.service, batch_id)
        sku2_file = Path(next(r['local_path'] for r in partial['results'] if r['sku'] == 'sku-02'))
        sku2_file.unlink()

        batch_contract.control_batch(self.service, batch_id, 'retry_failed')
        self.until(lambda: self._job(batch_id)['status'] in ('partial', 'failed', 'done') and self.service.control is None)

        job = self._job(batch_id)
        self.assertNotEqual(job['status'], 'done')
        self.assertIn('plan', job)
        self.assertFalse((self.service.root / 'automation-batches' / batch_id / 'results.json').exists())
        self.assertFalse(batch_contract.get_batch(self.service, batch_id, summary_only=True)['ready_to_fill'])
        detail = batch_contract.get_batch(self.service, batch_id)
        self.assertFalse(detail['ready_to_fill'])
        self.assertEqual(detail['complete_count'], 2)

        # Normal retry recovers ONLY the missing deliverable without touching intact sku-01 files.
        sku1_paths = {
            Path(r['local_path']): Path(r['local_path']).stat().st_mtime_ns
            for r in detail['results'] if r['sku'] == 'sku-01'
        }
        rerendered = []

        def spy_prepare(renderer, source, *args, **kwargs):
            rerendered.append(source.parent.name)
            return real_prepare(renderer, source, *args, **kwargs)

        with patch.object(parallel_batch, 'prepare_product', side_effect=spy_prepare):
            batch_contract.control_batch(self.service, batch_id, 'retry')
            self.until(lambda: self._job(batch_id)['status'] == 'done' and self.service.control is None)

        self.assertEqual(rerendered, ['second'])
        for p, mtime_ns in sku1_paths.items():
            self.assertEqual(p.stat().st_mtime_ns, mtime_ns)
        recovered = batch_contract.get_batch(self.service, batch_id)
        self.assertTrue(recovered['ready_to_fill'])
        self.assertEqual(recovered['complete_count'], 3)
        self.assertTrue(sku2_file.is_file())

    def test_p1_missing_product_ledger_blocks_done_keeps_summary_consistent_and_recovers(self):
        self.add_artwork('first', 'shirt', 'sku-01', 'red')
        self.add_artwork('second', 'frame', 'sku-02', 'blue')
        plan = self.plan()
        real_prepare = parallel_batch.prepare_product

        def fail_first(renderer, source, *args, **kwargs):
            if source.parent.name == 'first':
                raise PermissionError('fail shirt first')
            return real_prepare(renderer, source, *args, **kwargs)

        with patch.object(parallel_batch, 'prepare_product', side_effect=fail_first):
            batch_id = batch_contract.submit_batch(self.service, plan['plan_id'], 'p1-missing-ledger')['batch_id']
            self.until(lambda: self._job(batch_id)['status'] == 'partial' and self.service.control is None)

        # Delete products/3.json while keeping sku-02's rendered PNG intact on disk.
        ledger3 = self.service.root / 'automation-batches' / batch_id / 'products' / '3.json'
        self.assertTrue(ledger3.is_file())
        ledger3.unlink()

        batch_contract.control_batch(self.service, batch_id, 'retry_failed')
        self.until(lambda: self._job(batch_id)['status'] in ('partial', 'failed', 'done') and self.service.control is None)

        job = self._job(batch_id)
        self.assertNotEqual(job['status'], 'done')
        self.assertIn('plan', job)
        summary = batch_contract.get_batch(self.service, batch_id, summary_only=True)
        detail = batch_contract.get_batch(self.service, batch_id)
        self.assertFalse(summary['ready_to_fill'])
        self.assertFalse(detail['ready_to_fill'])
        self.assertIsNone(summary['manifest_path'])
        self.assertIsNone(detail['manifest_path'])

        # Normal retry rebuilds products/3.json from intact on-disk outputs with ZERO re-rendering.
        with patch.object(parallel_batch, 'prepare_product', side_effect=AssertionError('must not re-render intact files')):
            batch_contract.control_batch(self.service, batch_id, 'retry')
            self.until(lambda: self._job(batch_id)['status'] == 'done' and self.service.control is None)

        self.assertTrue(ledger3.is_file())
        recovered = batch_contract.get_batch(self.service, batch_id)
        self.assertTrue(recovered['ready_to_fill'])
        self.assertEqual(recovered['complete_count'], 3)

    def test_p1_results_json_permission_error_local_keeps_queue_running_and_recovers(self):
        self.add_artwork('first', 'shirt', 'sku-01', 'red', artwork_id='art-p1', variant_id='var-p1')
        self.add_artwork('second', 'frame', 'sku-02', 'blue', artwork_id='art-p2', variant_id='var-p2')
        plan_a = self.plan()
        self.document['export']['output'] = 'finished_b'
        plan_b = self.plan()
        real_prepare = parallel_batch.prepare_product

        def fail_second(renderer, source, *args, **kwargs):
            if source.parent.name == 'second':
                raise PermissionError('transient failure on frame')
            return real_prepare(renderer, source, *args, **kwargs)

        with patch.object(parallel_batch, 'prepare_product', side_effect=fail_second):
            batch_a = batch_contract.submit_batch(self.service, plan_a['plan_id'], 'p1-io-a')['batch_id']
            self.until(lambda: self._job(batch_a)['status'] == 'partial' and self.service.control is None)

        # Queue a pending batch B behind batch A and enable queue running so dispatch after A is verified.
        self.service.queue.command('hold')
        batch_b = batch_contract.submit_batch(self.service, plan_b['plan_id'], 'p1-io-b')['batch_id']
        self.assertEqual(self._job(batch_b)['status'], 'pending')

        orig_write_json = engine.write_json

        def deny_results_json(path, data):
            if Path(path).name == 'results.json' and Path(path).parent.name == batch_a:
                raise PermissionError('results.json locked by external reader')
            return orig_write_json(path, data)

        self.service.queue.running = True
        self.service.queue.held = False
        with patch.object(engine, 'write_json', side_effect=deny_results_json):
            batch_contract.control_batch(self.service, batch_a, 'retry_failed')
            self.until(lambda: self._job(batch_b)['status'] == 'done' and self.service.control is None)

        # Batch A must NOT falsely claim done/ready, must retain plan, and Batch B must have finished!
        job_a = self._job(batch_a)
        self.assertEqual(job_a['status'], 'failed')
        self.assertIn('plan', job_a)
        self.assertTrue(job_a.get('results_write_pending'))
        self.assertFalse(batch_contract.get_batch(self.service, batch_a, summary_only=True)['ready_to_fill'])
        self.assertFalse(batch_contract.get_batch(self.service, batch_a)['ready_to_fill'])
        self.assertEqual(self._job(batch_b)['status'], 'done')

        # Once the lock clears, retry_failed recovers batch A cleanly with ZERO re-rendering.
        with patch.object(parallel_batch, 'prepare_product', side_effect=AssertionError('must not re-render')):
            reply = batch_contract.control_batch(self.service, batch_a, 'retry_failed')
        self.assertEqual(reply['status'], 'done')
        results_file = self.service.root / 'automation-batches' / batch_a / 'results.json'
        self.assertTrue(results_file.is_file())
        done_a = batch_contract.get_batch(self.service, batch_a)
        self.assertTrue(done_a['ready_to_fill'])
        self.assertEqual(done_a['status'], 'done')
        self.assertNotIn('plan', self._job(batch_a))

    def test_p1_results_json_permission_error_cloud_does_not_fake_ready_and_recovers(self):
        self.add_artwork('first', 'shirt', 'sku-01', 'red', artwork_id='art-cp1', variant_id='var-cp1')
        self.add_artwork('second', 'frame', 'sku-02', 'blue', artwork_id='art-cp2', variant_id='var-cp2')
        self.document['export'].update(mode='cloud', format='jpg', skip_excel_export=True)
        plan = self.plan()
        cloud = self.service.cloud
        real_prepare = parallel_batch.prepare_product

        def fail_second(renderer, source, *args, **kwargs):
            if source.parent.name == 'second':
                raise PermissionError('transient failure on frame')
            return real_prepare(renderer, source, *args, **kwargs)

        with patch.object(cloud, 'schedule'), \
                patch.object(parallel_batch, 'prepare_product', side_effect=fail_second):
            batch_id = batch_contract.submit_batch(self.service, plan['plan_id'], 'p1-io-cloud')['batch_id']
            cloud_id = self._job(batch_id)['cloudId']
            self.until(lambda: self._job(batch_id)['status'] == 'failed' and self.service.control is None)

        with patch.object(cloud, 'schedule'):
            batch_contract.control_batch(self.service, batch_id, 'retry_failed')
            self.until(lambda: self._job(batch_id)['status'] == 'done' and self.service.control is None)

        folder = cloud.root / cloud_id
        sealed = json.loads((folder / 'items.json').read_bytes())
        receipt = [
            dict(number=i, file=item['file'], sha256=item['sha256'],
                 fileId=f'cio-{i}', url=cloud.api + f'/img/cio-{i}')
            for i, item in enumerate(sealed, 1)
        ]
        (folder / 'urls.json').write_text(json.dumps(dict(exportId=cloud_id, rows=receipt)), encoding='utf-8')

        orig_write_json = engine.write_json

        def deny_results_json(path, data):
            if Path(path).name == 'results.json' and Path(path).parent.name == batch_id:
                raise PermissionError('cloud results.json locked')
            return orig_write_json(path, data)

        with patch.object(engine, 'write_json', side_effect=deny_results_json):
            cloud.schedule(cloud_id)
            self.until(lambda: cloud.jobs[cloud_id]['upload'] == 'failed' and cloud.active is None)

        # Must NOT report ready_to_fill=True when results.json failed to write!
        self.assertEqual(cloud.jobs[cloud_id]['deliveryStage'], 'manifest')
        summary = batch_contract.get_batch(self.service, batch_id, summary_only=True)
        detail = batch_contract.get_batch(self.service, batch_id)
        self.assertEqual(summary['status'], 'delivery_stopped')
        self.assertFalse(summary['ready_to_fill'])
        self.assertFalse(detail['ready_to_fill'])
        self.assertFalse((self.service.root / 'automation-batches' / batch_id / 'results.json').exists())

        # Once the lock clears, control_batch(..., 'retry') skips re-upload and writes results.json.
        with patch.object(cloud, 'session', side_effect=AssertionError('must not re-upload')):
            batch_contract.control_batch(self.service, batch_id, 'retry')
            self.until(lambda: cloud.jobs[cloud_id]['upload'] == 'ready' and cloud.active is None)

        results_file = self.service.root / 'automation-batches' / batch_id / 'results.json'
        self.assertTrue(results_file.is_file())
        done = batch_contract.get_batch(self.service, batch_id)
        self.assertEqual((done['status'], done['upload'], done['ready_to_fill']), ('done', 'ready', True))
        self.assertEqual([r['url'] for r in done['results']], [r['url'] for r in receipt])

    def test_p1_2a_two_scene_missing_one_file_retry_preserves_sibling_and_completes_cloud(self):
        self.add_artwork('first', 'shirt', 'sku-01', 'red', artwork_id='art-2a1', variant_id='var-2a1')
        self.add_artwork('second', 'frame', 'sku-02', 'blue', artwork_id='art-2a2', variant_id='var-2a2')
        self.document['export'].update(mode='cloud', format='jpg', skip_excel_export=True)
        plan = self.plan()
        cloud = self.service.cloud
        real_prepare = parallel_batch.prepare_product

        def fail_frame(renderer, source, *args, **kwargs):
            if source.parent.name == 'second':
                raise PermissionError('transient failure on frame')
            return real_prepare(renderer, source, *args, **kwargs)

        with patch.object(cloud, 'schedule'), \
                patch.object(parallel_batch, 'prepare_product', side_effect=fail_frame):
            batch_id = batch_contract.submit_batch(self.service, plan['plan_id'], 'p1-2a-cloud')['batch_id']
            cloud_id = self._job(batch_id)['cloudId']
            self.until(lambda: self._job(batch_id)['status'] == 'failed' and self.service.control is None)

        detail1 = batch_contract.get_batch(self.service, batch_id)
        sku1_rows = [r for r in detail1['results'] if r['sku'] == 'sku-01']
        self.assertEqual(len(sku1_rows), 2)
        deleted_scene = Path(sku1_rows[0]['local_path'])
        intact_sibling = Path(sku1_rows[1]['local_path'])
        sibling_stat_before = intact_sibling.stat()
        sibling_bytes_before = intact_sibling.read_bytes()
        deleted_sha_before = sku1_rows[0]['sha256']
        deleted_scene.unlink()

        # retry_failed catches the missing deliverable and keeps plan recoverable without sealing items.json.
        with patch.object(cloud, 'schedule'):
            batch_contract.control_batch(self.service, batch_id, 'retry_failed')
            self.until(lambda: self._job(batch_id)['status'] == 'failed' and self.service.control is None)
        self.assertIn('plan', self._job(batch_id))
        folder = cloud.root / cloud_id
        self.assertFalse((folder / 'items.json').exists())

        # Normal retry repairs ONLY the single missing scene, never overwriting the intact sibling.
        prepare_calls = []

        def spy_prepare(renderer, source, *args, **kwargs):
            prepare_calls.append((source.parent.name, kwargs.get('scene_indices')))
            return real_prepare(renderer, source, *args, **kwargs)

        with patch.object(cloud, 'schedule'), \
                patch.object(parallel_batch, 'prepare_product', side_effect=spy_prepare):
            batch_contract.control_batch(self.service, batch_id, 'retry')
            self.until(lambda: self._job(batch_id)['status'] == 'done' and self.service.control is None)

        self.assertEqual(prepare_calls, [('first', [0])])
        sibling_stat_after = intact_sibling.stat()
        self.assertEqual(sibling_stat_after.st_ino, sibling_stat_before.st_ino)
        self.assertEqual(sibling_stat_after.st_mtime_ns, sibling_stat_before.st_mtime_ns)
        self.assertEqual(intact_sibling.read_bytes(), sibling_bytes_before)
        self.assertTrue(deleted_scene.is_file())
        self.assertEqual(parallel_batch.sha256(deleted_scene), deleted_sha_before)
        self.assertTrue((folder / 'items.json').is_file())

        sealed = json.loads((folder / 'items.json').read_bytes())
        receipt = [
            dict(number=i, file=item['file'], sha256=item['sha256'],
                 fileId=f'p2a-{i}', url=cloud.api + f'/img/p2a-{i}')
            for i, item in enumerate(sealed, 1)
        ]
        (folder / 'urls.json').write_text(json.dumps(dict(exportId=cloud_id, rows=receipt)), encoding='utf-8')
        cloud.schedule(cloud_id)
        self.until(lambda: cloud.jobs[cloud_id]['upload'] == 'ready' and cloud.active is None)

        done = batch_contract.get_batch(self.service, batch_id)
        self.assertEqual((done['status'], done['upload'], done['ready_to_fill']), ('done', 'ready', True))
        self.assertTrue((self.service.root / 'automation-batches' / batch_id / 'results.json').is_file())

    def test_p1_2b_summary_and_detail_counts_match_across_missing_and_hash_errors(self):
        self.add_artwork('first', 'shirt', 'sku-01', 'red')
        self.add_artwork('second', 'frame', 'sku-02', 'blue')
        real_prepare = parallel_batch.prepare_product

        def assert_consistent(batch_id):
            summary = batch_contract.get_batch(self.service, batch_id, summary_only=True)
            detail = batch_contract.get_batch(self.service, batch_id)
            for field in ('status', 'rendered_count', 'complete_count', 'complete_set_count',
                          'failed_count', 'failed_set_count', 'ready_to_fill'):
                self.assertEqual(summary[field], detail[field], f'{field}: summary={summary} detail={detail}')
            return summary, detail

        # Case 1: Local missing products/3.json
        plan_local = self.plan()
        with patch.object(parallel_batch, 'prepare_product',
                          side_effect=lambda r, s, *a, **kw: (_ for _ in ()).throw(PermissionError('fail'))
                          if s.parent.name == 'first' else real_prepare(r, s, *a, **kw)):
            b1 = batch_contract.submit_batch(self.service, plan_local['plan_id'], 'p1-2b-local-ledger')['batch_id']
            self.until(lambda: self._job(b1)['status'] == 'partial' and self.service.control is None)
        (self.service.root / 'automation-batches' / b1 / 'products' / '3.json').unlink()
        batch_contract.control_batch(self.service, b1, 'retry_failed')
        self.until(lambda: self._job(b1)['status'] in ('partial', 'failed', 'done') and self.service.control is None)
        s1, _ = assert_consistent(b1)
        self.assertEqual((s1['rendered_count'], s1['failed_count'], s1['ready_to_fill']), (2, 1, False))

        # Case 2: Local 2-scene missing 1 file
        self.document['export']['output'] = 'finished_2b_miss'
        plan_miss = self.plan()
        with patch.object(parallel_batch, 'prepare_product',
                          side_effect=lambda r, s, *a, **kw: (_ for _ in ()).throw(PermissionError('fail'))
                          if s.parent.name == 'second' else real_prepare(r, s, *a, **kw)):
            b2 = batch_contract.submit_batch(self.service, plan_miss['plan_id'], 'p1-2b-miss-one')['batch_id']
            self.until(lambda: self._job(b2)['status'] == 'partial' and self.service.control is None)
        d2_pre = batch_contract.get_batch(self.service, b2)
        Path(d2_pre['results'][0]['local_path']).unlink()
        batch_contract.control_batch(self.service, b2, 'retry_failed')
        self.until(lambda: self._job(b2)['status'] in ('partial', 'failed', 'done') and self.service.control is None)
        s2, _ = assert_consistent(b2)
        self.assertEqual((s2['rendered_count'], s2['complete_count'], s2['failed_count'], s2['ready_to_fill']),
                         (2, 2, 1, False))

        # Case 3: Local 2-scene hash mismatch on 1 file
        self.document['export']['output'] = 'finished_2b_hash'
        plan_hash = self.plan()
        with patch.object(parallel_batch, 'prepare_product',
                          side_effect=lambda r, s, *a, **kw: (_ for _ in ()).throw(PermissionError('fail'))
                          if s.parent.name == 'second' else real_prepare(r, s, *a, **kw)):
            b3 = batch_contract.submit_batch(self.service, plan_hash['plan_id'], 'p1-2b-hash-bad')['batch_id']
            self.until(lambda: self._job(b3)['status'] == 'partial' and self.service.control is None)
        d3_pre = batch_contract.get_batch(self.service, b3)
        Path(d3_pre['results'][0]['local_path']).write_bytes(b'corrupted-image-bytes')
        batch_contract.control_batch(self.service, b3, 'retry_failed')
        self.until(lambda: self._job(b3)['status'] in ('partial', 'failed', 'done') and self.service.control is None)
        s3, _ = assert_consistent(b3)
        self.assertEqual((s3['rendered_count'], s3['complete_count'], s3['failed_count'], s3['ready_to_fill']),
                         (2, 2, 1, False))

        # Case 4: Cloud missing products/3.json
        self.document['export'].update(mode='cloud', format='jpg', output='finished_2b_cloud', skip_excel_export=True)
        plan_cloud = self.plan()
        cloud = self.service.cloud
        with patch.object(cloud, 'schedule'), \
                patch.object(parallel_batch, 'prepare_product',
                             side_effect=lambda r, s, *a, **kw: (_ for _ in ()).throw(PermissionError('fail'))
                             if s.parent.name == 'first' else real_prepare(r, s, *a, **kw)):
            b4 = batch_contract.submit_batch(self.service, plan_cloud['plan_id'], 'p1-2b-cloud-ledger')['batch_id']
            self.until(lambda: self._job(b4)['status'] == 'failed' and self.service.control is None)
        (self.service.root / 'automation-batches' / b4 / 'products' / '3.json').unlink()
        with patch.object(cloud, 'schedule'):
            batch_contract.control_batch(self.service, b4, 'retry_failed')
            self.until(lambda: self._job(b4)['status'] == 'failed' and self.service.control is None)
        s4, _ = assert_consistent(b4)
        self.assertEqual((s4['rendered_count'], s4['failed_count'], s4['ready_to_fill']), (2, 1, False))

    def test_p1_2c_corrupted_product_ledgers_swapped_null_and_truncated(self):
        self.add_artwork('first', 'shirt', 'sku-01', 'red')
        self.add_artwork('second', 'frame', 'sku-02', 'blue')
        real_prepare = parallel_batch.prepare_product

        def run_partial(req_id, out_name):
            self.document['export']['output'] = out_name
            plan = self.plan()
            with patch.object(parallel_batch, 'prepare_product',
                              side_effect=lambda r, s, *a, **kw: (_ for _ in ()).throw(PermissionError('fail'))
                              if s.parent.name == 'second' else real_prepare(r, s, *a, **kw)):
                bid = batch_contract.submit_batch(self.service, plan['plan_id'], req_id)['batch_id']
                self.until(lambda: self._job(bid)['status'] == 'partial' and self.service.control is None)
            return bid

        # 1. Swapped & duplicated file entries in products/1.json
        b_swap = run_partial('p1-2c-swap', 'finished_2c_swap')
        p1 = self.service.root / 'automation-batches' / b_swap / 'products' / '1.json'
        doc = json.loads(p1.read_text(encoding='utf-8'))
        doc['files'] = [doc['files'][1], doc['files'][0]]
        p1.write_text(json.dumps(doc), encoding='utf-8')
        batch_contract.control_batch(self.service, b_swap, 'retry_failed')
        self.until(lambda: self._job(b_swap)['status'] != 'running' and self.service.control is None)
        self.assertNotEqual(self._job(b_swap)['status'], 'done')
        self.assertIn('plan', self._job(b_swap))
        detail_swap = batch_contract.get_batch(self.service, b_swap)
        self.assertFalse(detail_swap['ready_to_fill'])
        self.assertEqual(detail_swap['failed_count'], 2)

        # Also check duplicated entry (files[0], files[0])
        doc['files'] = [doc['files'][1], doc['files'][1]]
        p1.write_text(json.dumps(doc), encoding='utf-8')
        detail_dup = batch_contract.get_batch(self.service, b_swap)
        self.assertFalse(detail_dup['ready_to_fill'])
        self.assertGreaterEqual(detail_dup['failed_count'], 1)

        # 2. Top-level JSON null in products/1.json -> must NOT crash finished() or leave queue stuck in running
        b_null = run_partial('p1-2c-null', 'finished_2c_null')
        (self.service.root / 'automation-batches' / b_null / 'products' / '1.json').write_text('null', encoding='utf-8')
        batch_contract.control_batch(self.service, b_null, 'retry_failed')
        self.until(lambda: self._job(b_null)['status'] != 'running' and self.service.control is None)
        self.assertIn(self._job(b_null)['status'], ('partial', 'failed'))
        self.assertIn('plan', self._job(b_null))
        detail_null = batch_contract.get_batch(self.service, b_null)
        self.assertFalse(detail_null['ready_to_fill'])
        self.assertEqual(detail_null['failed_count'], 2)

        # 3. Truncated/corrupted JSON -> get_batch must NOT raise JSONDecodeError
        b_trunc = run_partial('p1-2c-trunc', 'finished_2c_trunc')
        (self.service.root / 'automation-batches' / b_trunc / 'products' / '1.json').write_text('{"files": [', encoding='utf-8')
        detail_trunc = batch_contract.get_batch(self.service, b_trunc)
        self.assertFalse(detail_trunc['ready_to_fill'])
        self.assertEqual(detail_trunc['failed_count'], 3)

    def test_p1_3a_cloud_queue_interleaving_race_and_local_normal_retry_refresh(self):
        self.add_artwork('first', 'shirt', 'sku-01', 'red', artwork_id='art-3a1', variant_id='var-3a1')
        self.add_artwork('second', 'frame', 'sku-02', 'blue', artwork_id='art-3a2', variant_id='var-3a2')
        real_prepare = parallel_batch.prepare_product

        # Part A: Deterministic 2-thread interleaving between cloud _write_workbook and task_queue.finished()
        # in BOTH orderings (queue_commits_first AND cloud_commits_first) for skip_excel_export True & False.
        for skip_excel in (True, False):
            for order in ('queue_commits_first', 'cloud_commits_first'):
                with self.subTest(skip_excel_export=skip_excel, order=order):
                    self.document['export'].update(
                        mode='cloud', format='jpg',
                        output=f'finished_3a_{skip_excel}_{order}',
                        skip_excel_export=skip_excel,
                    )
                    plan = self.plan()
                    cloud = self.service.cloud
                    with patch.object(cloud, 'schedule'), \
                            patch.object(parallel_batch, 'prepare_product',
                                         side_effect=lambda r, s, *a, **kw: (_ for _ in ()).throw(PermissionError('fail'))
                                         if s.parent.name == 'second' else real_prepare(r, s, *a, **kw)):
                        batch_id = batch_contract.submit_batch(
                            self.service, plan['plan_id'], f'p1-3a-race-{skip_excel}-{order}',
                        )['batch_id']
                        cloud_id = self._job(batch_id)['cloudId']
                        self.until(lambda: self._job(batch_id)['status'] == 'failed' and self.service.control is None)

                    folder = cloud.root / cloud_id
                    in_write_workbook = threading.Event()
                    allow_cloud_commit = threading.Event()
                    cloud_done = threading.Event()
                    orig_write_wb = cloud._write_workbook
                    orig_cloud_run = cloud.run
                    orig_finished = self.service.queue.finished
                    manifest_writes = []
                    orig_write_manifest = batch_contract.write_results_manifest

                    def spy_manifest(*args, **kwargs):
                        manifest_writes.append(threading.current_thread().name)
                        return orig_write_manifest(*args, **kwargs)

                    def staged_schedule(ident):
                        if ident == cloud_id and (folder / 'items.json').is_file():
                            sealed = json.loads((folder / 'items.json').read_bytes())
                            receipt = [
                                dict(number=i, file=item['file'], sha256=item['sha256'],
                                     fileId=f'race-{skip_excel}-{order}-{i}',
                                     url=cloud.api + f'/img/race-{skip_excel}-{order}-{i}')
                                for i, item in enumerate(sealed, 1)
                            ]
                            (folder / 'urls.json').write_text(
                                json.dumps(dict(exportId=cloud_id, rows=receipt)), encoding='utf-8',
                            )
                            def run_transfer():
                                try:
                                    cloud._transfer(cloud_id)
                                finally:
                                    cloud_done.set()
                            threading.Thread(target=run_transfer, daemon=True).start()

                    def gated_write_wb(ident, f):
                        in_write_workbook.set()
                        if order == 'queue_commits_first':
                            self.assertTrue(allow_cloud_commit.wait(8))
                        return orig_write_wb(ident, f)

                    def gated_cloud_run(prepared_plan):
                        result = orig_cloud_run(prepared_plan)
                        # Wait BEFORE service.lock is acquired by finished() so _transfer reaches _write_workbook cleanly.
                        self.assertTrue(in_write_workbook.wait(8))
                        if order == 'cloud_commits_first':
                            self.assertTrue(cloud_done.wait(8))
                        return result

                    def gated_finished(ident, stopped):
                        try:
                            return orig_finished(ident, stopped)
                        finally:
                            if ident == batch_id and order == 'queue_commits_first':
                                allow_cloud_commit.set()

                    with patch.object(cloud, 'schedule', side_effect=staged_schedule), \
                            patch.object(cloud, '_write_workbook', side_effect=gated_write_wb), \
                            patch.object(cloud, 'run', side_effect=gated_cloud_run), \
                            patch.object(self.service.queue, 'finished', side_effect=gated_finished), \
                            patch.object(batch_contract, 'write_results_manifest', side_effect=spy_manifest):
                        batch_contract.control_batch(self.service, batch_id, 'retry_failed')
                        self.until(lambda: self._job(batch_id)['status'] == 'done'
                                   and cloud.jobs[cloud_id]['upload'] == 'ready' and cloud.active is None)
                        self.assertTrue(cloud_done.wait(8))

                    self.assertEqual(len(manifest_writes), 1)
                    results_file = self.service.root / 'automation-batches' / batch_id / 'results.json'
                    self.assertTrue(results_file.is_file())
                    summary = batch_contract.get_batch(self.service, batch_id, summary_only=True)
                    self.assertTrue(summary['ready_to_fill'])
                    self.assertEqual(summary['manifest_path'], str(results_file))

        # Part B: Local missing ledger -> normal retry MUST still enforce results.json write (and block done on PermissionError).
        self.document['export'].update(mode='local', format='png', output='finished_3a_local')
        self.document['export'].pop('skip_excel_export', None)
        plan_local = self.plan()
        with patch.object(parallel_batch, 'prepare_product',
                          side_effect=lambda r, s, *a, **kw: (_ for _ in ()).throw(PermissionError('fail'))
                          if s.parent.name == 'first' else real_prepare(r, s, *a, **kw)):
            bid = batch_contract.submit_batch(self.service, plan_local['plan_id'], 'p1-3a-local-retry')['batch_id']
            self.until(lambda: self._job(bid)['status'] == 'partial' and self.service.control is None)
        (self.service.root / 'automation-batches' / bid / 'products' / '3.json').unlink()
        batch_contract.control_batch(self.service, bid, 'retry_failed')
        self.until(lambda: self._job(bid)['status'] == 'partial' and self.service.control is None)

        orig_write_json = engine.write_json

        def deny_results(path, data):
            if Path(path).name == 'results.json' and Path(path).parent.name == bid:
                raise PermissionError('results.json locked on normal retry')
            return orig_write_json(path, data)

        with patch.object(engine, 'write_json', side_effect=deny_results):
            batch_contract.control_batch(self.service, bid, 'retry')
            self.until(lambda: self._job(bid)['status'] == 'failed' and self.service.control is None)

        self.assertTrue(self._job(bid).get('results_write_pending'))
        self.assertIn('plan', self._job(bid))
        self.assertFalse(batch_contract.get_batch(self.service, bid, summary_only=True)['ready_to_fill'])
        batch_contract.control_batch(self.service, bid, 'retry_failed')
        self.assertEqual(self._job(bid)['status'], 'done')
        self.assertTrue((self.service.root / 'automation-batches' / bid / 'results.json').is_file())

    def test_p1_5_get_batch_detail_snapshot_prevents_cross_state_splice_on_stop(self):
        self.add_artwork('first', 'shirt', 'sku-01', 'red')
        self.add_artwork('second', 'frame', 'sku-02', 'blue')
        plan = self.plan()
        real_prepare = parallel_batch.prepare_product
        entered_second = threading.Event()
        release_second = threading.Event()
        detail_snapshotted = threading.Event()
        allow_detail_continue = threading.Event()
        self.addCleanup(release_second.set)
        self.addCleanup(allow_detail_continue.set)

        def gated_prepare(renderer, source, *args, **kwargs):
            if source.parent.name == 'second':
                entered_second.set()
                self.assertTrue(release_second.wait(10))
                self.service.control.stop.set()
            return real_prepare(renderer, source, *args, **kwargs)

        orig_stored_plan = batch_contract._stored_plan
        detail_thread_id = [None]

        def paused_stored_plan(service, plan_id):
            if threading.get_ident() == detail_thread_id[0]:
                detail_snapshotted.set()
                self.assertTrue(allow_detail_continue.wait(10))
            return orig_stored_plan(service, plan_id)

        detail_result = {}

        def poll_detail(bid):
            detail_thread_id[0] = threading.get_ident()
            detail_result['value'] = batch_contract.get_batch(self.service, bid)

        with patch.object(parallel_batch, 'prepare_product', side_effect=gated_prepare), \
                patch.object(batch_contract, '_stored_plan', side_effect=paused_stored_plan):
            batch_id = batch_contract.submit_batch(self.service, plan['plan_id'], 'p1-5-splice-stop')['batch_id']
            self.assertTrue(entered_second.wait(8))
            t = threading.Thread(target=poll_detail, args=(batch_id,), daemon=True)
            t.start()
            self.assertTrue(detail_snapshotted.wait(8))
            # While get_batch is paused after taking its snapshot, trigger stop and wait until job is 'stopped' & task is 'done'.
            release_second.set()
            self.until(lambda: self._job(batch_id)['status'] == 'stopped' and self.service.control is None)
            self.assertEqual(self.service.task['status'], 'done')
            allow_detail_continue.set()
            t.join(timeout=8)
            self.assertFalse(t.is_alive())

        polled = detail_result['value']
        self.assertNotEqual(polled['status'], 'done')
        self.assertFalse(polled['ready_to_fill'])
        self.assertIsNone(polled['manifest_path'])
        self.assertFalse((self.service.root / 'automation-batches' / batch_id / 'results.json').exists())
        summary = batch_contract.get_batch(self.service, batch_id, summary_only=True)
        self.assertEqual(summary['status'], 'stopped')
        self.assertFalse(summary['ready_to_fill'])

    def test_contract_retry_failed_rejects_running_and_pre_render_failures(self):
        self.add_artwork('first', 'shirt', 'sku-01', 'red')
        self.add_artwork('second', 'frame', 'sku-02', 'blue')
        plan = self.plan()

        entered, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        orig_run = self.service.run_prepared_batch

        def hold_run(prepared):
            entered.set()
            if not release.wait(10):
                raise TimeoutError('gate timeout')
            return orig_run(prepared)

        with patch.object(self.service, 'run_prepared_batch', side_effect=hold_run):
            batch_id = batch_contract.submit_batch(self.service, plan['plan_id'], 'reject-running')['batch_id']
            self.assertTrue(entered.wait(5))
            with self.assertRaisesRegex(ValueError, '运行中'):
                batch_contract.control_batch(self.service, batch_id, 'retry_failed')
            with self.assertRaisesRegex(ValueError, '等待当前任务'):
                self.service.queue.command('retry_failed', batch_id)
            release.set()
            self.until(lambda: self._job(batch_id)['status'] == 'done')

        self.service.queue.command('hold')
        failed_pre = batch_contract.submit_batch(self.service, plan['plan_id'], 'reject-prerender')['batch_id']
        (self.root / 'frame.psd').write_bytes(b'modified-before-start')
        self.service.queue.command('start')
        self.until(lambda: self._job(failed_pre)['status'] == 'failed')
        with self.assertRaisesRegex(ValueError, '没有可单独重跑'):
            batch_contract.control_batch(self.service, failed_pre, 'retry_failed')
        with self.assertRaisesRegex(ValueError, '没有可单独重跑'):
            self.service.queue.command('retry_failed', failed_pre)

    def test_mcp_tools_registry_keeps_31_valid_tools_and_control_batch_enum(self):
        self.assertEqual(len(mcp_tools.TOOLS), 31)
        self.assertEqual(len(set(mcp_tools.TOOL_NAMES)), 31)
        for entry in mcp_tools.TOOLS:
            schema = entry['inputSchema']
            self.assertEqual(schema['type'], 'object')
            self.assertIsInstance(schema['properties'], dict)
            self.assertIsInstance(schema['required'], list)
            self.assertIs(schema['additionalProperties'], False)
        control_schema = next(t['inputSchema'] for t in mcp_tools.TOOLS if t['name'] == 'control_batch')
        self.assertIn('retry_failed', control_schema['properties']['action']['enum'])
        self.assertTrue({'pause', 'continue', 'retry', 'retry_failed', 'start', 'stop'} <=
                        set(control_schema['properties']['action']['enum']))

    def test_r3_p0_2c_cross_batch_copied_product_ledger_is_rejected_and_keeps_plan(self):
        self.add_artwork('first', 'shirt', 'sku-01', 'red', artwork_id='art-2c1', variant_id='var-2c1')
        self.add_artwork('second', 'frame', 'sku-02', 'blue', artwork_id='art-2c2', variant_id='var-2c2')
        plan = self.plan()

        # Batch A succeeds completely.
        batch_a = batch_contract.submit_batch(self.service, plan['plan_id'], 'r3-p0-2c-batch-a')['batch_id']
        self.until(lambda: self._job(batch_a)['status'] == 'done' and self.service.control is None)
        ledger_a = json.loads(
            (self.service.root / 'automation-batches' / batch_a / 'products' / '1.json').read_text(encoding='utf-8')
        )
        self.assertEqual(ledger_a['batch_id'], batch_a)

        # Batch B (same plan/output root, different template run dir) fails on 'first'.
        real_prepare = parallel_batch.prepare_product
        with patch.object(
            parallel_batch, 'prepare_product',
            side_effect=lambda r, s, *a, **kw: (_ for _ in ()).throw(PermissionError('fail first'))
            if s.parent.name == 'first' else real_prepare(r, s, *a, **kw),
        ):
            batch_b = batch_contract.submit_batch(self.service, plan['plan_id'], 'r3-p0-2c-batch-b')['batch_id']
            self.until(lambda: self._job(batch_b)['status'] == 'partial' and self.service.control is None)

        ledger_b_path = self.service.root / 'automation-batches' / batch_b / 'products' / '1.json'
        # 1) Direct copy of Batch A's products/1.json into Batch B is rejected.
        ledger_b_path.write_text(json.dumps(ledger_a, ensure_ascii=False), encoding='utf-8')
        check_direct = batch_contract.verify_completed_batch(self.service, self._job(batch_b)['plan'], job=self._job(batch_b))
        self.assertFalse(check_direct['ok'])
        detail_direct = batch_contract.get_batch(self.service, batch_b)
        self.assertFalse(detail_direct['ready_to_fill'])
        self.assertEqual(detail_direct['failed_count'], 2)
        self.assertIn('plan', self._job(batch_b))

        # 2) Even if metadata fields are stripped from the copied ledger, Batch A's output dir & run records are rejected.
        stripped = {k: v for k, v in ledger_a.items() if k not in ('batch_id', 'template_id', 'source', 'source_sha256')}
        ledger_b_path.write_text(json.dumps(stripped, ensure_ascii=False), encoding='utf-8')
        check_stripped = batch_contract.verify_completed_batch(self.service, self._job(batch_b)['plan'], job=self._job(batch_b))
        self.assertFalse(check_stripped['ok'])
        detail_stripped = batch_contract.get_batch(self.service, batch_b)
        self.assertFalse(detail_stripped['ready_to_fill'])
        self.assertEqual(detail_stripped['failed_count'], 2)
        self.assertIsNone(detail_stripped['results'][0]['local_path'])
        self.assertIn('plan', self._job(batch_b))
        self.assertFalse((self.service.root / 'automation-batches' / batch_b / 'results.json').exists())

        # 3) Legitimate retry_failed produces genuine outputs in Batch B's own directory and settles cleanly.
        batch_contract.control_batch(self.service, batch_b, 'retry_failed')
        self.until(lambda: self._job(batch_b)['status'] == 'done' and self.service.control is None)
        done_b = batch_contract.get_batch(self.service, batch_b)
        self.assertTrue(done_b['ready_to_fill'])
        self.assertNotEqual(
            Path(done_b['results'][0]['local_path']).resolve(),
            Path(ledger_a['files'][0]['local_path']).resolve(),
        )

    def test_r3_p1_2a1_external_copy_sibling_is_never_resigned_or_laundered(self):
        self.add_artwork('first', 'shirt', 'sku-01', 'red')
        self.add_artwork('second', 'frame', 'sku-02', 'blue')
        out_dir = Path(tempfile.mkdtemp(prefix='r3_2a1_out_'))
        self.addCleanup(shutil.rmtree, out_dir, True)
        self.document['export']['output'] = str(out_dir)
        plan = self.plan()
        real_prepare = parallel_batch.prepare_product

        with patch.object(
            parallel_batch, 'prepare_product',
            side_effect=lambda r, s, *a, **kw: (_ for _ in ()).throw(PermissionError('fail second'))
            if s.parent.name == 'second' else real_prepare(r, s, *a, **kw),
        ):
            batch_id = batch_contract.submit_batch(self.service, plan['plan_id'], 'r3-p1-2a1-launder')['batch_id']
            self.until(lambda: self._job(batch_id)['status'] == 'partial' and self.service.control is None)

        detail = batch_contract.get_batch(self.service, batch_id)
        slot4_path = Path(next(r['local_path'] for r in detail['results'] if r['sku'] == 'sku-01' and r['slot'] == 4))
        slot1_path = Path(next(r['local_path'] for r in detail['results'] if r['sku'] == 'sku-01' and r['slot'] == 1))
        orig_stat = slot4_path.stat()
        orig_bytes = slot4_path.read_bytes()

        # Replace intact sibling slot4 with an external copy: identical bytes and identical mtime_ns, DIFFERENT inode.
        tmp_copy = slot4_path.parent.parent / 'external_copy_tmp.png'
        tmp_copy.write_bytes(orig_bytes)
        slot4_path.unlink()
        tmp_copy.rename(slot4_path)
        os.utime(slot4_path, ns=(orig_stat.st_atime_ns, orig_stat.st_mtime_ns))
        foreign_stat = slot4_path.stat()
        self.assertNotEqual(foreign_stat.st_ino, orig_stat.st_ino)
        self.assertEqual(foreign_stat.st_mtime_ns, orig_stat.st_mtime_ns)

        # Also remove slot1 so normal retry attempts partial repair of sku-01.
        slot1_path.unlink()

        batch_contract.control_batch(self.service, batch_id, 'retry')
        self.until(lambda: self._job(batch_id)['status'] in ('partial', 'failed', 'done') and self.service.control is None)

        # Must NOT succeed, must NOT overwrite the external copy, and must NOT launder its inode into local_ids/local_proof.
        self.assertNotEqual(self._job(batch_id)['status'], 'done')
        self.assertEqual(slot4_path.stat().st_ino, foreign_stat.st_ino)
        self.assertEqual(slot4_path.read_bytes(), orig_bytes)

        shirt_entry = next(h for h in self.service.history if h.get('queue_id') == batch_id and 'shirt' in h.get('template_ids', []))
        preview = self.service.batch_cleanup.preview(path=shirt_entry['path'])
        self.assertEqual(preview['deleteCount'], 1)
        self.assertEqual(preview['keepCount'], 1)
        self.assertIn(str(slot4_path), [ex['path'] for ex in preview['retainedExamples']])

    def test_r3_p1_2a2_cloud_repair_survives_deleted_sku_dir_transient_render_and_ledger_error(self):
        import nas_spool

        self.add_artwork('first', 'shirt', 'sku-01', 'red', artwork_id='art-2a2-1', variant_id='var-2a2-1')
        self.add_artwork('second', 'frame', 'sku-02', 'blue', artwork_id='art-2a2-2', variant_id='var-2a2-2')
        real_prepare = parallel_batch.prepare_product

        # Part A: Missing 1 scene + transient render error on retry 1 -> retry 2 still only renders the 1 missing scene
        # and preserves the intact sibling's inode/mtime while cloud accepts the repair cleanly.
        self.document['export'].update(mode='cloud', format='jpg', output='finished_r3_2a2_a', skip_excel_export=True)
        plan_a = self.plan()
        cloud = self.service.cloud
        with patch.object(cloud, 'schedule'), \
                patch.object(
                    parallel_batch, 'prepare_product',
                    side_effect=lambda r, s, *a, **kw: (_ for _ in ()).throw(PermissionError('fail second'))
                    if s.parent.name == 'second' else real_prepare(r, s, *a, **kw),
                ):
            bid_a = batch_contract.submit_batch(self.service, plan_a['plan_id'], 'r3-p1-2a2-transient')['batch_id']
            cid_a = self._job(bid_a)['cloudId']
            self.until(lambda: self._job(bid_a)['status'] == 'failed' and self.service.control is None)

        detail_a = batch_contract.get_batch(self.service, bid_a)
        slot4_a = Path(next(r['local_path'] for r in detail_a['results'] if r['sku'] == 'sku-01' and r['slot'] == 4))
        slot1_a = Path(next(r['local_path'] for r in detail_a['results'] if r['sku'] == 'sku-01' and r['slot'] == 1))
        before_slot4 = (slot4_a.stat().st_ino, slot4_a.stat().st_mtime_ns)
        slot1_a.unlink()

        # Retry 1: transient render failure on 'first' during partial repair.
        with patch.object(cloud, 'schedule'), \
                patch.object(
                    parallel_batch, 'prepare_product',
                    side_effect=lambda r, s, *a, **kw: (_ for _ in ()).throw(OSError('transient render error'))
                    if s.parent.name == 'first' else real_prepare(r, s, *a, **kw),
                ):
            batch_contract.control_batch(self.service, bid_a, 'retry')
            self.until(lambda: self._job(bid_a)['status'] == 'failed' and self.service.control is None)

        # Retry 2: succeeds, only renders the 1 missing scene, keeps intact sibling untouched, and settles cloud cleanly.
        first_scene_calls = []

        def spy_prepare(r, s, *a, **kw):
            if s.parent.name == 'first':
                first_scene_calls.append(kw.get('scene_indices'))
            return real_prepare(r, s, *a, **kw)

        folder_a = cloud.root / cid_a
        with patch.object(cloud, 'schedule'), \
                patch.object(parallel_batch, 'prepare_product', side_effect=spy_prepare):
            batch_contract.control_batch(self.service, bid_a, 'retry')
            self.until(lambda: self._job(bid_a)['status'] == 'done' and self.service.control is None)

        self.assertEqual(len(first_scene_calls), 1)
        self.assertEqual(len(first_scene_calls[0]), 1)
        self.assertEqual((slot4_a.stat().st_ino, slot4_a.stat().st_mtime_ns), before_slot4)
        self.assertTrue((folder_a / 'items.json').is_file())

        # Part B: Whole SKU directory deleted + post-publish Ledger.product PermissionError -> retry 2 reuses published
        # files with persisted pending_repairs and settles cloud cleanly without "已登记的本机成品被替换".
        self.document['export'].update(mode='cloud', format='jpg', output='finished_r3_2a2_b', skip_excel_export=True)
        plan_b = self.plan()
        with patch.object(cloud, 'schedule'), \
                patch.object(
                    parallel_batch, 'prepare_product',
                    side_effect=lambda r, s, *a, **kw: (_ for _ in ()).throw(PermissionError('fail second'))
                    if s.parent.name == 'second' else real_prepare(r, s, *a, **kw),
                ):
            bid_b = batch_contract.submit_batch(self.service, plan_b['plan_id'], 'r3-p1-2a2-wholedir')['batch_id']
            cid_b = self._job(bid_b)['cloudId']
            self.until(lambda: self._job(bid_b)['status'] == 'failed' and self.service.control is None)

        detail_b = batch_contract.get_batch(self.service, bid_b)
        sku01_dir = Path(next(r['local_path'] for r in detail_b['results'] if r['sku'] == 'sku-01')).parent
        shutil.rmtree(sku01_dir)
        self.assertFalse(sku01_dir.exists())

        real_ledger_product = nas_spool.Ledger.product
        ledger_injected = [False]

        def fail_first_ledger(self_ledger, record, *args, **kwargs):
            if not ledger_injected[0] and any('sku-01' in o for o in record.get('outputs', ())):
                ledger_injected[0] = True
                raise PermissionError('transient ledger sqlite lock')
            return real_ledger_product(self_ledger, record, *args, **kwargs)

        with patch.object(cloud, 'schedule'), \
                patch.object(nas_spool.Ledger, 'product', fail_first_ledger):
            batch_contract.control_batch(self.service, bid_b, 'retry')
            self.until(lambda: self._job(bid_b)['status'] == 'failed' and self.service.control is None)

        self.assertTrue(ledger_injected[0])
        self.assertTrue(sku01_dir.is_dir())

        # Retry 2: must NOT re-render sku-01 (already repaired on disk with persisted pending_repairs) and must settle cleanly.
        re_renders_b = []

        def spy_prepare_b(r, s, *a, **kw):
            re_renders_b.append(s.parent.name)
            return real_prepare(r, s, *a, **kw)

        folder_b = cloud.root / cid_b
        with patch.object(cloud, 'schedule'), \
                patch.object(parallel_batch, 'prepare_product', side_effect=spy_prepare_b):
            batch_contract.control_batch(self.service, bid_b, 'retry')
            self.until(lambda: self._job(bid_b)['status'] == 'done' and self.service.control is None)

        self.assertNotIn('first', re_renders_b)
        sealed_b = json.loads((folder_b / 'items.json').read_bytes())
        receipt_b = [
            dict(number=i, file=item['file'], sha256=item['sha256'],
                 fileId=f'r3-2a2-{i}', url=cloud.api + f'/img/r3-2a2-{i}')
            for i, item in enumerate(sealed_b, 1)
        ]
        (folder_b / 'urls.json').write_text(json.dumps(dict(exportId=cid_b, rows=receipt_b)), encoding='utf-8')
        cloud._transfer(cid_b)
        self.until(lambda: cloud.jobs[cid_b]['upload'] == 'ready' and cloud.active is None)
        done_b = batch_contract.get_batch(self.service, bid_b)
        self.assertTrue(done_b['ready_to_fill'])
        self.assertEqual(done_b['complete_count'], 3)

    def test_r3_p1_2b_cloud_terminal_summary_and_detail_counts_match_strictly(self):
        self.add_artwork('first', 'shirt', 'sku-01', 'red')
        self.add_artwork('second', 'frame', 'sku-02', 'blue')
        real_prepare = parallel_batch.prepare_product
        cloud = self.service.cloud

        for variant in ('missing_file', 'bad_hash', 'dup_record'):
            with self.subTest(variant=variant):
                self.document['export'].update(
                    mode='cloud', format='jpg', output=f'finished_r3_2b_{variant}', skip_excel_export=True,
                )
                plan = self.plan()
                with patch.object(cloud, 'schedule'), \
                        patch.object(
                            parallel_batch, 'prepare_product',
                            side_effect=lambda r, s, *a, **kw: (_ for _ in ()).throw(PermissionError('fail second'))
                            if s.parent.name == 'second' else real_prepare(r, s, *a, **kw),
                        ):
                    bid = batch_contract.submit_batch(self.service, plan['plan_id'], f'r3-p1-2b-{variant}')['batch_id']
                    cid = self._job(bid)['cloudId']
                    self.until(lambda: self._job(bid)['status'] == 'failed' and self.service.control is None)

                # Confirm sku-01's 2 uploaded links in cloud.sqlite3 while cloud job status.json still has confirmed=0.
                folder = cloud.root / cid
                saved_batch = json.loads((folder / 'plan.json').read_bytes())['cloud']
                detail_before = batch_contract.get_batch(self.service, bid)
                sku01_rows = [r for r in detail_before['results'] if r['sku'] == 'sku-01']
                with sqlite3.connect(folder / 'cloud.sqlite3') as ckpt:
                    ckpt.execute('CREATE TABLE checkpoint(owner TEXT, meta TEXT)')
                    ckpt.execute('CREATE TABLE checkpoint_item(owner TEXT, itemId TEXT, data TEXT)')
                    owner = saved_batch['owner']
                    meta = dict(ownerId=owner, clientTaskId=saved_batch['batchId'], groupId=saved_batch['groupId'])
                    ckpt.execute('INSERT INTO checkpoint VALUES (?,?)', (owner, json.dumps(meta)))
                    for idx, row in enumerate(sku01_rows, 1):
                        item = dict(
                            id=str(idx), status='success', relativePath=row['relative_path'],
                            sha256=row['sha256'], fileId=f'ck-{variant}-{idx}',
                            url=cloud.api + f'/img/ck-{variant}-{idx}',
                        )
                        ckpt.execute('INSERT INTO checkpoint_item VALUES (?,?,?)', (owner, str(idx), json.dumps(item)))
                ckpt.close()

                # Corrupt one of sku-01's deliverables/ledger entries, then run retry_failed (which renders second).
                if variant == 'missing_file':
                    Path(sku01_rows[1]['local_path']).unlink()
                elif variant == 'bad_hash':
                    Path(sku01_rows[1]['local_path']).write_bytes(b'corrupted-image-bytes')
                elif variant == 'dup_record':
                    p1 = self.service.root / 'automation-batches' / bid / 'products' / '1.json'
                    data = json.loads(p1.read_text(encoding='utf-8'))
                    data['files'][1] = dict(data['files'][0])
                    p1.write_text(json.dumps(data, ensure_ascii=False), encoding='utf-8')

                with patch.object(cloud, 'schedule'):
                    batch_contract.control_batch(self.service, bid, 'retry_failed')
                    self.until(lambda: self._job(bid)['status'] in ('partial', 'failed') and self.service.control is None)

                summary = batch_contract.get_batch(self.service, bid, summary_only=True)
                detail = batch_contract.get_batch(self.service, bid, summary_only=False)
                for field in (
                    'complete_count', 'confirmed_count', 'complete_set_count',
                    'rendered_count', 'failed_count', 'failed_set_count', 'ready_to_fill',
                ):
                    self.assertEqual(summary[field], detail[field], f'{variant} mismatch on {field}')
                self.assertEqual(summary['complete_count'], 1)
                self.assertEqual(summary['confirmed_count'], 1)
                self.assertFalse(summary['ready_to_fill'])

    def test_r3_p1_3a_secondary_verification_value_error_does_not_stall_queue(self):
        self.add_artwork('first', 'shirt', 'sku-01', 'red', artwork_id='art-3a-v1', variant_id='var-3a-v1')
        self.add_artwork('second', 'frame', 'sku-02', 'blue', artwork_id='art-3a-v2', variant_id='var-3a-v2')
        plan = self.plan()
        real_prepare = parallel_batch.prepare_product

        with patch.object(
            parallel_batch, 'prepare_product',
            side_effect=lambda r, s, *a, **kw: (_ for _ in ()).throw(PermissionError('fail first'))
            if s.parent.name == 'first' else real_prepare(r, s, *a, **kw),
        ):
            batch_1 = batch_contract.submit_batch(self.service, plan['plan_id'], 'r3-p1-3a-b1')['batch_id']
            self.until(lambda: self._job(batch_1)['status'] == 'partial' and self.service.control is None)

        # Hold queue, queue batch_2 behind batch_1, then retry batch_1 via queue start while injecting
        # a one-shot PermissionError during write_results_manifest's secondary sha256 check (which raises ValueError).
        self.service.queue.command('hold')
        batch_2 = batch_contract.submit_batch(self.service, plan['plan_id'], 'r3-p1-3a-b2')['batch_id']
        self.assertEqual(self._job(batch_2)['status'], 'pending')

        # Mark batch_1 for manifest refresh via retry, place it ahead of batch_2 so batch_1 runs first, batch_2 runs second.
        self.service.queue.command('retry', batch_1)
        self.service.queue.command('up', batch_1)
        with self.service.lock:
            self._job(batch_1)['results_refresh_required'] = True

        real_sha256 = parallel_batch.sha256
        orig_write_manifest = batch_contract.write_results_manifest
        in_manifest = [False]
        injected = [False]

        def wrapped_manifest(*args, **kwargs):
            in_manifest[0] = True
            try:
                return orig_write_manifest(*args, **kwargs)
            finally:
                in_manifest[0] = False

        def flaky_sha256(path):
            if in_manifest[0] and not injected[0]:
                injected[0] = True
                raise PermissionError('transient read lock during manifest verification')
            return real_sha256(path)

        with patch.object(batch_contract, 'write_results_manifest', side_effect=wrapped_manifest), \
                patch.object(parallel_batch, 'sha256', side_effect=flaky_sha256):
            self.service.queue.command('start')
            # batch_1 MUST drop cleanly to 'failed' (not stuck in 'running') AND batch_2 MUST be dispatched and finish 'done'!
            self.until(lambda: self._job(batch_1)['status'] == 'failed'
                       and self._job(batch_2)['status'] == 'done'
                       and self.service.control is None)

        self.assertTrue(injected[0])
        self.assertTrue(self._job(batch_1).get('results_write_pending'))
        self.assertIn('plan', self._job(batch_1))
        self.assertFalse(batch_contract.get_batch(self.service, batch_1, summary_only=True)['ready_to_fill'])

        # Once the transient read lock clears, retry_failed recovers batch_1 cleanly to 'done'.
        batch_contract.control_batch(self.service, batch_1, 'retry_failed')
        self.assertEqual(self._job(batch_1)['status'], 'done')
        self.assertTrue((self.service.root / 'automation-batches' / batch_1 / 'results.json').is_file())
        done_1 = batch_contract.get_batch(self.service, batch_1)
        self.assertTrue(done_1['ready_to_fill'])
        self.assertEqual(done_1['complete_count'], 3)

    def test_r3_p2_cloud_first_manifest_write_failure_syncs_cloud_manifest_stage_and_recovers(self):
        self.add_artwork('first', 'shirt', 'sku-01', 'red', artwork_id='art-p2-1', variant_id='var-p2-1')
        self.add_artwork('second', 'frame', 'sku-02', 'blue', artwork_id='art-p2-2', variant_id='var-p2-2')
        real_prepare = parallel_batch.prepare_product
        cloud = self.service.cloud

        for recovery_mode in ('cloud_retry', 'control_retry_failed'):
            with self.subTest(recovery_mode=recovery_mode):
                self.document['export'].update(
                    mode='cloud', format='jpg', output=f'finished_r3_p2_{recovery_mode}', skip_excel_export=True,
                )
                plan = self.plan()
                with patch.object(cloud, 'schedule'), \
                        patch.object(
                            parallel_batch, 'prepare_product',
                            side_effect=lambda r, s, *a, **kw: (_ for _ in ()).throw(PermissionError('fail second'))
                            if s.parent.name == 'second' else real_prepare(r, s, *a, **kw),
                        ):
                    bid = batch_contract.submit_batch(self.service, plan['plan_id'], f'r3-p2-{recovery_mode}')['batch_id']
                    cid = self._job(bid)['cloudId']
                    self.until(lambda: self._job(bid)['status'] == 'failed' and self.service.control is None)

                folder = cloud.root / cid
                cloud_done = threading.Event()
                orig_cloud_run = cloud.run
                orig_write_json = engine.write_json

                def staged_schedule(ident):
                    if ident == cid and (folder / 'items.json').is_file():
                        sealed = json.loads((folder / 'items.json').read_bytes())
                        receipt = [
                            dict(number=i, file=item['file'], sha256=item['sha256'],
                                 fileId=f'p2-{recovery_mode}-{i}', url=cloud.api + f'/img/p2-{recovery_mode}-{i}')
                            for i, item in enumerate(sealed, 1)
                        ]
                        (folder / 'urls.json').write_text(
                            json.dumps(dict(exportId=cid, rows=receipt)), encoding='utf-8',
                        )
                        def run_transfer():
                            try:
                                cloud._transfer(cid)
                            finally:
                                cloud_done.set()
                        threading.Thread(target=run_transfer, daemon=True).start()

                def wait_cloud_first(prepared_plan):
                    result = orig_cloud_run(prepared_plan)
                    self.assertTrue(cloud_done.wait(8))
                    return result

                def deny_results(path, data):
                    if Path(path).name == 'results.json' and Path(path).parent.name == bid:
                        raise PermissionError('results.json locked when queue finishes second')
                    return orig_write_json(path, data)

                with patch.object(cloud, 'schedule', side_effect=staged_schedule), \
                        patch.object(cloud, 'run', side_effect=wait_cloud_first), \
                        patch.object(engine, 'write_json', side_effect=deny_results):
                    batch_contract.control_batch(self.service, bid, 'retry_failed')
                    self.until(lambda: self._job(bid)['status'] == 'failed' and self.service.control is None)

                # Cloud side MUST be synchronized to failed + deliveryStage='manifest' (matching queue-first order).
                self.assertEqual(cloud.jobs[cid]['upload'], 'failed')
                self.assertEqual(cloud.jobs[cid].get('deliveryStage'), 'manifest')
                self.assertIn('results.json', cloud.jobs[cid].get('message', ''))
                self.assertTrue(self._job(bid).get('results_write_pending'))
                self.assertFalse(batch_contract.get_batch(self.service, bid, summary_only=True)['ready_to_fill'])

                # Verify both recovery paths: UI '重试写入清单' (cloud.command retry) and control_batch retry_failed.
                if recovery_mode == 'cloud_retry':
                    cloud.command(cid, 'retry')
                    self.until(lambda: self._job(bid)['status'] == 'done'
                               and cloud.jobs[cid]['upload'] == 'ready' and cloud.active is None)
                else:
                    batch_contract.control_batch(self.service, bid, 'retry_failed')
                    self.assertEqual(self._job(bid)['status'], 'done')
                    self.assertEqual(cloud.jobs[cid]['upload'], 'ready')

                results_file = self.service.root / 'automation-batches' / bid / 'results.json'
                self.assertTrue(results_file.is_file())
                done = batch_contract.get_batch(self.service, bid)
                self.assertTrue(done['ready_to_fill'])
                self.assertEqual(done['complete_count'], 3)

    def test_r4_1_retry_clears_results_write_pending_and_cloud_does_not_delete_running_plan(self):
        self.add_artwork('first', 'shirt', 'sku-01', 'red', artwork_id='art-r41-1', variant_id='var-r41-1')
        self.add_artwork('second', 'frame', 'sku-02', 'blue', artwork_id='art-r41-2', variant_id='var-r41-2')
        self.document['export'].update(mode='cloud', format='jpg', output='finished_r4_1', skip_excel_export=True)
        plan = self.plan()
        real_prepare = parallel_batch.prepare_product
        cloud = self.service.cloud

        # Step 1: Put batch into cloud-first manifest failure (results_write_pending=True, cloud upload='failed').
        with patch.object(cloud, 'schedule'), \
                patch.object(
                    parallel_batch, 'prepare_product',
                    side_effect=lambda r, s, *a, **kw: (_ for _ in ()).throw(PermissionError('fail second'))
                    if s.parent.name == 'second' else real_prepare(r, s, *a, **kw),
                ):
            bid = batch_contract.submit_batch(self.service, plan['plan_id'], 'r4-1-running-plan')['batch_id']
            cid = self._job(bid)['cloudId']
            self.until(lambda: self._job(bid)['status'] == 'failed' and self.service.control is None)

        folder = cloud.root / cid
        cloud_done1 = threading.Event()
        orig_cloud_run = cloud.run
        orig_write_json = engine.write_json

        def staged_schedule(ident, done_ev):
            if ident == cid and (folder / 'items.json').is_file():
                sealed = json.loads((folder / 'items.json').read_bytes())
                receipt = [
                    dict(number=i, file=item['file'], sha256=item['sha256'],
                         fileId=f'r41-{i}', url=cloud.api + f'/img/r41-{i}')
                    for i, item in enumerate(sealed, 1)
                ]
                (folder / 'urls.json').write_text(
                    json.dumps(dict(exportId=cid, rows=receipt)), encoding='utf-8',
                )
                def run_transfer():
                    try:
                        cloud._transfer(cid)
                    finally:
                        done_ev.set()
                threading.Thread(target=run_transfer, daemon=True).start()

        with patch.object(cloud, 'schedule', side_effect=lambda i: staged_schedule(i, cloud_done1)), \
                patch.object(cloud, 'run', side_effect=lambda p: (orig_cloud_run(p), cloud_done1.wait(8))[0]), \
                patch.object(engine, 'write_json',
                             side_effect=lambda p, d: (_ for _ in ()).throw(PermissionError('locked'))
                             if Path(p).name == 'results.json' and Path(p).parent.name == bid else orig_write_json(p, d)):
            batch_contract.control_batch(self.service, bid, 'retry_failed')
            self.until(lambda: self._job(bid)['status'] == 'failed' and self.service.control is None)

        self.assertTrue(self._job(bid).get('results_write_pending'))
        self.assertEqual(cloud.jobs[cid]['upload'], 'failed')

        # Step 2: Run normal retry; while job is 'running', let cloud _transfer run to completion BEFORE cloud.run exits.
        # Cloud must NOT delete 'plan' or flip the running job to 'done'; finished() must close cleanly with no KeyError.
        cloud_done2 = threading.Event()
        observed_while_running = {}

        def gated_retry_run(prepared_plan):
            observed_while_running['write_pending'] = self._job(bid).get('results_write_pending')
            res = orig_cloud_run(prepared_plan)
            self.assertTrue(cloud_done2.wait(8))
            observed_while_running['status_after_cloud'] = self._job(bid)['status']
            observed_while_running['has_plan_after_cloud'] = 'plan' in self._job(bid)
            return res

        with patch.object(cloud, 'schedule', side_effect=lambda i: staged_schedule(i, cloud_done2)), \
                patch.object(cloud, 'run', side_effect=gated_retry_run):
            batch_contract.control_batch(self.service, bid, 'retry')
            self.until(lambda: self._job(bid)['status'] == 'done'
                       and cloud.jobs[cid]['upload'] == 'ready' and self.service.control is None)

        self.assertFalse(observed_while_running['write_pending'])
        self.assertEqual(observed_while_running['status_after_cloud'], 'running')
        self.assertTrue(observed_while_running['has_plan_after_cloud'])
        self.assertTrue((self.service.root / 'automation-batches' / bid / 'results.json').is_file())
        self.assertTrue(batch_contract.get_batch(self.service, bid)['ready_to_fill'])

    def test_r4_2_retry_failed_manifest_shortcut_verifies_formal_receipt_and_xlsx(self):
        self.add_artwork('first', 'shirt', 'sku-01', 'red')
        self.add_artwork('second', 'frame', 'sku-02', 'blue')
        real_prepare = parallel_batch.prepare_product
        cloud = self.service.cloud
        orig_cloud_run = cloud.run
        orig_write_json = engine.write_json

        def trigger_cloud_first_manifest_failure(tag, skip_excel):
            self.document['export'].update(
                mode='cloud', format='jpg', output=f'finished_r4_2_{tag}', skip_excel_export=skip_excel,
            )
            plan = self.plan()
            with patch.object(cloud, 'schedule'), \
                    patch.object(
                        parallel_batch, 'prepare_product',
                        side_effect=lambda r, s, *a, **kw: (_ for _ in ()).throw(PermissionError('fail second'))
                        if s.parent.name == 'second' else real_prepare(r, s, *a, **kw),
                    ):
                bid = batch_contract.submit_batch(self.service, plan['plan_id'], f'r4-2-{tag}')['batch_id']
                cid = self._job(bid)['cloudId']
                self.until(lambda: self._job(bid)['status'] == 'failed' and self.service.control is None)

            folder = cloud.root / cid
            cloud_done = threading.Event()

            def staged_schedule(ident):
                if ident == cid and (folder / 'items.json').is_file():
                    sealed = json.loads((folder / 'items.json').read_bytes())
                    receipt = [
                        dict(number=i, file=item['file'], sha256=item['sha256'],
                             fileId=f'r42-{tag}-{i}', url=cloud.api + f'/img/r42-{tag}-{i}')
                        for i, item in enumerate(sealed, 1)
                    ]
                    (folder / 'urls.json').write_text(
                        json.dumps(dict(exportId=cid, rows=receipt)), encoding='utf-8',
                    )
                    def run_transfer():
                        try:
                            cloud._transfer(cid)
                        finally:
                            cloud_done.set()
                    threading.Thread(target=run_transfer, daemon=True).start()

            with patch.object(cloud, 'schedule', side_effect=staged_schedule), \
                    patch.object(cloud, 'run', side_effect=lambda p: (orig_cloud_run(p), cloud_done.wait(8))[0]), \
                    patch.object(engine, 'write_json',
                                 side_effect=lambda p, d: (_ for _ in ()).throw(PermissionError('locked'))
                                 if Path(p).name == 'results.json' and Path(p).parent.name == bid else orig_write_json(p, d)):
                batch_contract.control_batch(self.service, bid, 'retry_failed')
                self.until(lambda: self._job(bid)['status'] == 'failed' and self.service.control is None)
            return bid, cid, folder

        # Case A: urls.json missing (even if cloud.sqlite3 has all links) -> retry_failed shortcut MUST reject & keep plan.
        bid_a, cid_a, folder_a = trigger_cloud_first_manifest_failure('no_urls', True)
        receipt_a = json.loads((folder_a / 'urls.json').read_text(encoding='utf-8'))['rows']
        saved_batch_a = json.loads((folder_a / 'plan.json').read_bytes())['cloud']
        with sqlite3.connect(folder_a / 'cloud.sqlite3') as ckpt:
            ckpt.execute('CREATE TABLE checkpoint(owner TEXT, meta TEXT)')
            ckpt.execute('CREATE TABLE checkpoint_item(owner TEXT, itemId TEXT, data TEXT)')
            owner = saved_batch_a['owner']
            meta = dict(ownerId=owner, clientTaskId=saved_batch_a['batchId'], groupId=saved_batch_a['groupId'])
            ckpt.execute('INSERT INTO checkpoint VALUES (?,?)', (owner, json.dumps(meta)))
            for row in receipt_a:
                item = dict(id=str(row['number']), status='success', relativePath=row['file'],
                            sha256=row['sha256'], fileId=row['fileId'], url=row['url'])
                ckpt.execute('INSERT INTO checkpoint_item VALUES (?,?,?)', (owner, str(row['number']), json.dumps(item)))
        ckpt.close()
        (folder_a / 'urls.json').unlink()
        with self.assertRaisesRegex(ValueError, 'urls.json'):
            batch_contract.control_batch(self.service, bid_a, 'retry_failed')
        self.assertEqual(self._job(bid_a)['status'], 'failed')
        self.assertEqual(cloud.jobs[cid_a]['upload'], 'failed')
        self.assertIn('plan', self._job(bid_a))
        self.assertFalse((self.service.root / 'automation-batches' / bid_a / 'results.json').exists())

        # Case B: skip_excel_export=False and workbook .xlsx deleted -> retry_failed shortcut MUST reject & keep plan.
        bid_b, cid_b, folder_b = trigger_cloud_first_manifest_failure('no_xlsx', False)
        wb_path = Path(cloud.jobs[cid_b]['workbookPath'])
        self.assertTrue(wb_path.is_file())
        wb_path.unlink()
        with self.assertRaisesRegex(ValueError, 'Excel'):
            batch_contract.control_batch(self.service, bid_b, 'retry_failed')
        self.assertEqual(self._job(bid_b)['status'], 'failed')
        self.assertEqual(cloud.jobs[cid_b]['upload'], 'failed')
        self.assertIn('plan', self._job(bid_b))
        self.assertFalse((self.service.root / 'automation-batches' / bid_b / 'results.json').exists())

        # Cloud retry regenerates the missing .xlsx and settles cleanly.
        cloud.command(cid_b, 'retry')
        self.until(lambda: self._job(bid_b)['status'] == 'done'
                   and cloud.jobs[cid_b]['upload'] == 'ready' and cloud.active is None)
        self.assertTrue(wb_path.is_file())
        self.assertTrue((self.service.root / 'automation-batches' / bid_b / 'results.json').is_file())

    def test_r4_3_summary_and_detail_stay_synced_on_queue_first_manifest_failure_and_after_recovery(self):
        self.add_artwork('first', 'shirt', 'sku-01', 'red')
        self.add_artwork('second', 'frame', 'sku-02', 'blue')
        self.document['export'].update(mode='cloud', format='jpg', output='finished_r4_3', skip_excel_export=True)
        plan = self.plan()
        real_prepare = parallel_batch.prepare_product
        cloud = self.service.cloud

        # Initial partial failure on second.
        with patch.object(cloud, 'schedule'), \
                patch.object(
                    parallel_batch, 'prepare_product',
                    side_effect=lambda r, s, *a, **kw: (_ for _ in ()).throw(PermissionError('fail second'))
                    if s.parent.name == 'second' else real_prepare(r, s, *a, **kw),
                ):
            bid = batch_contract.submit_batch(self.service, plan['plan_id'], 'r4-3-sync')['batch_id']
            cid = self._job(bid)['cloudId']
            self.until(lambda: self._job(bid)['status'] == 'failed' and self.service.control is None)

        # Retry_failed finishes queue FIRST (status='done', refreshContractResults=True).
        with patch.object(cloud, 'schedule'):
            batch_contract.control_batch(self.service, bid, 'retry_failed')
            self.until(lambda: self._job(bid)['status'] == 'done' and self.service.control is None)

        folder = cloud.root / cid
        sealed = json.loads((folder / 'items.json').read_bytes())
        receipt = [
            dict(number=i, file=item['file'], sha256=item['sha256'],
                 fileId=f'r43-{i}', url=cloud.api + f'/img/r43-{i}')
            for i, item in enumerate(sealed, 1)
        ]
        (folder / 'urls.json').write_text(json.dumps(dict(exportId=cid, rows=receipt)), encoding='utf-8')

        # Remove 1 rendered file of sku-01 right before cloud _transfer -> commit_ready fails write_results_manifest.
        detail_pre = batch_contract.get_batch(self.service, bid)
        removed_file = Path(next(r['local_path'] for r in detail_pre['results'] if r['sku'] == 'sku-01' and r['slot'] == 4))
        backup_bytes = removed_file.read_bytes()
        removed_file.unlink()

        cloud._transfer(cid)
        self.until(lambda: cloud.jobs[cid]['upload'] == 'failed' and cloud.active is None)
        self.assertEqual(cloud.jobs[cid].get('deliveryStage'), 'manifest')

        # Summary and detail MUST agree strictly on every count while in failed/manifest state.
        summary_fail = batch_contract.get_batch(self.service, bid, summary_only=True)
        detail_fail = batch_contract.get_batch(self.service, bid, summary_only=False)
        for field in (
            'rendered_count', 'complete_count', 'complete_set_count',
            'confirmed_count', 'failed_count', 'failed_set_count', 'ready_to_fill',
        ):
            self.assertEqual(summary_fail[field], detail_fail[field], f'manifest-fail mismatch on {field}')
        self.assertEqual(summary_fail['failed_count'], 1)
        self.assertEqual(summary_fail['failed_set_count'], 1)
        self.assertFalse(summary_fail['ready_to_fill'])

        # Restore file and recover via UI cloud retry -> failed_count/failed_set_count MUST reset to 0 in summary & detail.
        removed_file.write_bytes(backup_bytes)
        cloud.command(cid, 'retry')
        self.until(lambda: cloud.jobs[cid]['upload'] == 'ready' and cloud.active is None)

        summary_ok = batch_contract.get_batch(self.service, bid, summary_only=True)
        detail_ok = batch_contract.get_batch(self.service, bid, summary_only=False)
        manifest_data = json.loads((self.service.root / 'automation-batches' / bid / 'results.json').read_text(encoding='utf-8'))
        for field in (
            'rendered_count', 'complete_count', 'complete_set_count',
            'confirmed_count', 'failed_count', 'failed_set_count', 'ready_to_fill',
        ):
            self.assertEqual(summary_ok[field], detail_ok[field], f'recovered mismatch on {field}')
            self.assertEqual(summary_ok[field], manifest_data[field], f'manifest mismatch on {field}')
        self.assertEqual((summary_ok['failed_count'], summary_ok['failed_set_count']), (0, 0))
        self.assertTrue(summary_ok['ready_to_fill'])

    def test_r4_4_nul_byte_local_path_and_non_dict_identity_never_crash_or_stall_queue(self):
        self.add_artwork('first', 'shirt', 'sku-01', 'red')
        self.add_artwork('second', 'frame', 'sku-02', 'blue')
        plan = self.plan()
        real_prepare = parallel_batch.prepare_product

        with patch.object(
            parallel_batch, 'prepare_product',
            side_effect=lambda r, s, *a, **kw: (_ for _ in ()).throw(PermissionError('fail second'))
            if s.parent.name == 'second' else real_prepare(r, s, *a, **kw),
        ):
            bid1 = batch_contract.submit_batch(self.service, plan['plan_id'], 'r4-4-b1')['batch_id']
            self.until(lambda: self._job(bid1)['status'] == 'partial' and self.service.control is None)

        # Case A: Embedded NUL byte in products/1.json local_path must NOT raise ValueError in get_batch or stall queue.
        p1 = self.service.root / 'automation-batches' / bid1 / 'products' / '1.json'
        data = json.loads(p1.read_text(encoding='utf-8'))
        data['files'][0]['local_path'] = data['files'][0]['local_path'] + '\x00evil'
        p1.write_text(json.dumps(data, ensure_ascii=False), encoding='utf-8')

        detail_nul = batch_contract.get_batch(self.service, bid1)
        self.assertFalse(detail_nul['ready_to_fill'])
        self.assertGreaterEqual(detail_nul['failed_count'], 1)

        # Queue batch 2 behind batch 1 and run retry_failed on batch 1 -> batch 1 must finish cleanly (not stuck running)
        # and batch 2 must dispatch & complete!
        self.service.queue.command('hold')
        bid2 = batch_contract.submit_batch(self.service, plan['plan_id'], 'r4-4-b2')['batch_id']
        self.assertEqual(self._job(bid2)['status'], 'pending')
        batch_contract.control_batch(self.service, bid1, 'retry_failed')
        self.until(lambda: self._job(bid1)['status'] in ('partial', 'failed') and self.service.control is None)
        self.service.queue.command('start')
        self.until(lambda: self._job(bid2)['status'] == 'done' and self.service.control is None)

        # Case B: Corrupt non-dict 'identity' (a non-empty list) in 运行状态.json must NOT raise AttributeError.
        shirt_entry = next(h for h in self.service.history if h.get('queue_id') == bid1 and 'shirt' in h.get('template_ids', []))
        state_path = Path(shirt_entry['path']) / '运行状态.json'
        state_obj = json.loads(state_path.read_text(encoding='utf-8'))
        state_obj['identity'] = ['corrupted-list', 123]
        state_path.write_text(json.dumps(state_obj, ensure_ascii=False), encoding='utf-8')

        detail_list_ident = batch_contract.get_batch(self.service, bid1)
        self.assertFalse(detail_list_ident['ready_to_fill'])
        check_list_ident = batch_contract.verify_completed_batch(
            self.service, self._job(bid1)['plan'], job=self._job(bid1),
        )
        self.assertFalse(check_list_ident['ok'])

    def test_r4_5_tampered_local_proof_never_laundered_and_foreign_file_never_overwritten(self):
        self.add_artwork('first', 'shirt', 'sku-01', 'red')
        self.add_artwork('second', 'frame', 'sku-02', 'blue')
        out_dir = Path(tempfile.mkdtemp(prefix='r4_5_out_'))
        self.addCleanup(shutil.rmtree, out_dir, True)
        self.document['export']['output'] = str(out_dir)
        plan = self.plan()
        real_prepare = parallel_batch.prepare_product

        with patch.object(
            parallel_batch, 'prepare_product',
            side_effect=lambda r, s, *a, **kw: (_ for _ in ()).throw(PermissionError('fail second'))
            if s.parent.name == 'second' else real_prepare(r, s, *a, **kw),
        ):
            bid = batch_contract.submit_batch(self.service, plan['plan_id'], 'r4-5-proof')['batch_id']
            self.until(lambda: self._job(bid)['status'] == 'partial' and self.service.control is None)

        detail = batch_contract.get_batch(self.service, bid)
        slot4 = Path(next(r['local_path'] for r in detail['results'] if r['sku'] == 'sku-01' and r['slot'] == 4))
        slot1 = Path(next(r['local_path'] for r in detail['results'] if r['sku'] == 'sku-01' and r['slot'] == 1))
        orig_stat = slot4.stat()
        orig_bytes = slot4.read_bytes()

        # Replace slot4 with an external copy (different inode, identical bytes & mtime) AND forge local_ids
        # in 运行状态.json + 批次进度追加.jsonl to match the external copy's new inode (making local_proof invalid).
        tmp = slot4.parent.parent / 'foreign_r4_5.png'
        tmp.write_bytes(orig_bytes)
        slot4.unlink()
        tmp.rename(slot4)
        os.utime(slot4, ns=(orig_stat.st_atime_ns, orig_stat.st_mtime_ns))
        foreign_stat = slot4.stat()
        self.assertNotEqual(foreign_stat.st_ino, orig_stat.st_ino)
        forged_id = [str(foreign_stat.st_dev), str(foreign_stat.st_ino), foreign_stat.st_size, foreign_stat.st_mtime_ns]

        shirt_entry = next(h for h in self.service.history if h.get('queue_id') == bid and 'shirt' in h.get('template_ids', []))
        shirt_dir = Path(shirt_entry['path'])
        state_path = shirt_dir / '运行状态.json'
        state_obj = json.loads(state_path.read_text(encoding='utf-8'))
        key = next(iter(state_obj['records']))
        slot4_rel = next(o for o in state_obj['records'][key]['outputs'] if o.endswith(slot4.name))
        state_obj['records'][key]['local_ids'][slot4_rel] = forged_id
        state_path.write_text(json.dumps(state_obj, ensure_ascii=False), encoding='utf-8')
        (shirt_dir / parallel_batch.JOURNAL).write_text('', encoding='utf-8')

        slot1.unlink()
        batch_contract.control_batch(self.service, bid, 'retry')
        self.until(lambda: self._job(bid)['status'] in ('partial', 'failed', 'done') and self.service.control is None)

        # Must reject (invalid local_proof), keep external file untouched, and NOT launder it into batch_delete ownership.
        self.assertNotEqual(self._job(bid)['status'], 'done')
        self.assertEqual(slot4.stat().st_ino, foreign_stat.st_ino)
        self.assertEqual(slot4.read_bytes(), orig_bytes)
        preview = self.service.batch_cleanup.preview(path=shirt_entry['path'])
        self.assertEqual(preview['deleteCount'], 1)
        self.assertEqual(preview['keepCount'], 1)
        self.assertIn(str(slot4), [ex['path'] for ex in preview['retainedExamples']])

        # Also: if local_ids is missing completely and a foreign file with DIFFERENT bytes sits at slot4, never overwrite it.
        foreign_bytes = b'unrelated-user-file-must-not-be-overwritten'
        slot4.write_bytes(foreign_bytes)
        state_obj2 = json.loads(state_path.read_text(encoding='utf-8'))
        state_obj2['records'][key].pop('local_ids', None)
        state_obj2['records'][key].pop('local_proof', None)
        state_path.write_text(json.dumps(state_obj2, ensure_ascii=False), encoding='utf-8')
        (shirt_dir / parallel_batch.JOURNAL).write_text('', encoding='utf-8')

        batch_contract.control_batch(self.service, bid, 'retry')
        self.until(lambda: self._job(bid)['status'] in ('partial', 'failed', 'done') and self.service.control is None)
        self.assertNotEqual(self._job(bid)['status'], 'done')
        self.assertEqual(slot4.read_bytes(), foreign_bytes)

    def test_r4_6_retry_failed_shares_per_scene_repair_and_keeps_sibling_proof(self):
        self.add_artwork('first', 'shirt', 'sku-01', 'red')
        self.add_artwork('second', 'frame', 'sku-02', 'blue')
        out_dir = Path(tempfile.mkdtemp(prefix='r4_6_out_'))
        self.addCleanup(shutil.rmtree, out_dir, True)
        self.document['export'].update(mode='cloud', format='jpg', output=str(out_dir), skip_excel_export=True)
        plan = self.plan()
        real_prepare = parallel_batch.prepare_product
        cloud = self.service.cloud

        # Initial run: first succeeds (2 scenes with valid local_proof), second fails.
        with patch.object(cloud, 'schedule'), \
                patch.object(
                    parallel_batch, 'prepare_product',
                    side_effect=lambda r, s, *a, **kw: (_ for _ in ()).throw(PermissionError('fail second'))
                    if s.parent.name == 'second' else real_prepare(r, s, *a, **kw),
                ):
            bid = batch_contract.submit_batch(self.service, plan['plan_id'], 'r4-6-retry-failed-scene')['batch_id']
            cid = self._job(bid)['cloudId']
            self.until(lambda: self._job(bid)['status'] == 'failed' and self.service.control is None)

        detail = batch_contract.get_batch(self.service, bid)
        slot4 = Path(next(r['local_path'] for r in detail['results'] if r['sku'] == 'sku-01' and r['slot'] == 4))
        slot1 = Path(next(r['local_path'] for r in detail['results'] if r['sku'] == 'sku-01' and r['slot'] == 1))
        before_slot4 = (slot4.stat().st_ino, slot4.stat().st_mtime_ns)

        shirt_entry = next(h for h in self.service.history if h.get('queue_id') == bid and 'shirt' in h.get('template_ids', []))
        shirt_dir = Path(shirt_entry['path'])
        state_before = json.loads((shirt_dir / '运行状态.json').read_text(encoding='utf-8'))
        first_key = next(iter(state_before['records']))
        slot4_rel = next(o for o in state_before['records'][first_key]['outputs'] if o.endswith(slot4.name))
        orig_slot4_id = list(state_before['records'][first_key]['local_ids'][slot4_rel])

        # Delete slot1, run normal retry with a transient error on first so first becomes '失败' with prior_success.
        slot1.unlink()
        with patch.object(cloud, 'schedule'), \
                patch.object(
                    parallel_batch, 'prepare_product',
                    side_effect=lambda r, s, *a, **kw: (_ for _ in ()).throw(OSError('transient render error'))
                    if s.parent.name == 'first' else real_prepare(r, s, *a, **kw),
                ):
            batch_contract.control_batch(self.service, bid, 'retry')
            self.until(lambda: self._job(bid)['status'] == 'failed' and self.service.control is None)

        # Now recover via retry_failed: MUST only render the 1 missing scene, keep intact slot4 untouched,
        # preserve orig_slot4_id (NOT an unpublished stage inode!), and keep valid batch_delete ownership + cloud seal.
        first_scene_calls = []

        def spy_prepare(r, s, *a, **kw):
            if s.parent.name == 'first':
                first_scene_calls.append(kw.get('scene_indices'))
            return real_prepare(r, s, *a, **kw)

        with patch.object(cloud, 'schedule'), \
                patch.object(parallel_batch, 'prepare_product', side_effect=spy_prepare):
            batch_contract.control_batch(self.service, bid, 'retry_failed')
            self.until(lambda: self._job(bid)['status'] == 'done' and self.service.control is None)

        self.assertEqual(len(first_scene_calls), 1)
        self.assertEqual(len(first_scene_calls[0]), 1)
        self.assertEqual((slot4.stat().st_ino, slot4.stat().st_mtime_ns), before_slot4)
        self.assertTrue((cloud.root / cid / 'items.json').is_file())

        state_after = json.loads((shirt_dir / '运行状态.json').read_text(encoding='utf-8'))
        self.assertEqual(state_after['records'][first_key]['local_ids'][slot4_rel], orig_slot4_id)
        owned_after = self.service.batch_cleanup.owned_ids(
            shirt_entry, shirt_dir, shirt_dir, first_key, state_after['records'][first_key],
        )
        self.assertEqual(owned_after.get(slot4_rel), orig_slot4_id)
        self.assertEqual(len(owned_after), 2)
        preview = self.service.batch_cleanup.preview(path=shirt_entry['path'])
        self.assertEqual(preview['deleteCount'], 3)
        self.assertEqual(preview['keepCount'], 0)


if __name__ == '__main__':
    unittest.main()

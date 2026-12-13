"""Focused unit tests for M1 headless compatibility upgrades."""
import json
import os
import sqlite3
import tempfile
import threading
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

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
    def _reset_loader(self):
        saved = (rust_engine._LOAD_ATTEMPTED, rust_engine._LIB, rust_engine._ENGINE_INFO_CACHE)
        rust_engine._LOAD_ATTEMPTED = False
        rust_engine._LIB = None
        rust_engine._ENGINE_INFO_CACHE = None

        def restore():
            rust_engine._LOAD_ATTEMPTED, rust_engine._LIB, rust_engine._ENGINE_INFO_CACHE = saved

        self.addCleanup(restore)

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
        saved_k32 = rust_engine._KERNEL32
        rust_engine._KERNEL32 = None
        self.addCleanup(setattr, rust_engine, '_KERNEL32', saved_k32)
        with patch.object(rust_engine.sys, 'platform', 'linux'):
            self.assertIsNone(rust_engine._get_kernel32())
            self.assertIsNone(rust_engine.get_current_thread_priority())
            self.assertFalse(rust_engine.set_current_thread_below_normal())
            self.assertFalse(rust_engine.set_current_thread_normal())

    def test_parallel_batch_skips_win32_thread_initializer_on_linux(self):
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
            self.assertEqual(len(seen), 1)
            self.assertIsNone(seen[0][1])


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

    def test_artwork_and_variant_id_passthrough_and_omission_compatibility(self):
        self.add_artwork('first', 'shirt', 'sku-01', 'red')
        self.add_artwork('second', 'frame', 'sku-02', 'blue')
        plan_omitted = self.plan()

        # Explicit None must stay 100% compatible with omitted fields (identical plan_id).
        self.document['artworks'][0]['artwork_id'] = None
        self.document['artworks'][0]['variant_id'] = None
        plan_none = self.plan()
        self.assertEqual(plan_omitted['plan_id'], plan_none['plan_id'])
        for ex in plan_omitted['examples']:
            self.assertNotIn('artwork_id', ex)
            self.assertNotIn('variant_id', ex)

        # Invalid types / blank strings must be rejected strictly.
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

        # Valid passthrough values propagate through plan, product results, get_batch, and results.json.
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
        self.until(lambda: self.service.queue.jobs[-1]['status'] == 'done')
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

        # Strict bool check
        for bad in ('true', 1, 0, None, []):
            with self.subTest(bad=bad):
                self.document['export']['skip_excel_export'] = bad
                with self.assertRaisesRegex(ValueError, 'skip_excel_export'):
                    self.plan()

        # False matches omitted plan_id
        self.document['export'].pop('skip_excel_export')
        plan_default = self.plan()
        self.document['export']['skip_excel_export'] = False
        plan_false = self.plan()
        self.assertEqual(plan_default['plan_id'], plan_false['plan_id'])

        # skip_excel_export=True skips xlsx creation while keeping urls.json, results.json, ready_to_fill=True
        self.document['export']['skip_excel_export'] = True
        plan_skip = self.plan()
        self.assertNotEqual(plan_skip['plan_id'], plan_default['plan_id'])

        cloud = self.service.cloud
        with patch.object(cloud, 'retry_delays', ()), \
                patch.object(cloud, 'session', side_effect=ConnectionError('test offline')):
            batch_id = batch_contract.submit_batch(self.service, plan_skip['plan_id'], 'cloud-skip-xlsx')['batch_id']
            cloud_id = self.service.queue.jobs[-1]['cloudId']
            self.until(lambda: self.service.queue.jobs[-1]['status'] == 'done' and cloud.active is None)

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

        # skip_excel_export=False still generates the Excel workbook as before.
        self.document['export']['output'] = 'finished_with_xlsx'
        self.document['export']['skip_excel_export'] = False
        plan_with_xlsx = self.plan()
        with patch.object(cloud, 'retry_delays', ()), \
                patch.object(cloud, 'session', side_effect=ConnectionError('test offline')):
            batch_xlsx = batch_contract.submit_batch(self.service, plan_with_xlsx['plan_id'], 'cloud-with-xlsx')['batch_id']
            cloud_id_xlsx = self.service.queue.jobs[-1]['cloudId']
            self.until(lambda: self.service.queue.jobs[-1]['status'] == 'done' and cloud.active is None)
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
            self.until(lambda: self.service.queue.jobs[-1]['status'] == 'partial')

        partial = batch_contract.get_batch(self.service, batch_id)
        self.assertEqual((partial['status'], partial['complete_count'], partial['failed_count']), ('partial', 3, 2))
        self.assertFalse(partial['ready_to_fill'])
        succeeded_files = {
            Path(row['local_path']): (Path(row['local_path']).stat().st_mtime_ns, Path(row['local_path']).read_bytes())
            for row in partial['results'] if row['local_path']
        }
        self.assertEqual(len(succeeded_files), 3)

        # Even if a succeeded source from a completed template is no longer present, retry_failed only touches failed items.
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
            self.until(lambda: self.service.queue.jobs[-1]['status'] == 'done')

        self.assertEqual(rendered_sources, ['second'])
        self.assertEqual(opened_templates, ['shirt', 'shirt'])
        for path, (mtime_ns, content) in succeeded_files.items():
            self.assertEqual(path.stat().st_mtime_ns, mtime_ns)
            self.assertEqual(path.read_bytes(), content)

        # results.json must already be freshly written right after retry_failed completes.
        results_file = self.service.root / 'automation-batches' / batch_id / 'results.json'
        self.assertTrue(results_file.is_file())
        manifest_doc = json.loads(results_file.read_text(encoding='utf-8'))
        self.assertTrue(manifest_doc['ready_to_fill'])
        self.assertEqual((manifest_doc['complete_count'], manifest_doc['failed_count']), (5, 0))
        self.assertEqual(
            {(r['sku'], r['artwork_id'], r['variant_id'], r['error']) for r in manifest_doc['results']},
            {('sku-01', 'art-1', 'var-1', None), ('sku-02', 'art-2', 'var-2', None), ('sku-03', 'art-3', 'var-3', None)},
        )

        summary = batch_contract.get_batch(self.service, batch_id, summary_only=True)
        self.assertEqual((summary['status'], summary['complete_count'], summary['failed_count']), ('done', 5, 0))
        self.assertEqual(summary['manifest_path'], str(results_file))

        # No failed items left -> retry_failed must reject cleanly.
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
            cloud_id = self.service.queue.jobs[-1]['cloudId']
            self.until(lambda: self.service.queue.jobs[-1]['status'] == 'failed' and self.service.control is None)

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
            self.until(lambda: self.service.queue.jobs[-1]['status'] == 'done' and self.service.control is None)

        self.assertEqual(retried_sources, ['second'])
        self.assertEqual(ledger_calls, [[3]])
        self.assertEqual(cloud.jobs[cloud_id]['render'], 'complete')
        sealed = json.loads((folder / 'items.json').read_bytes())
        self.assertEqual(len(sealed), 3)
        with closing(sqlite3.connect(folder / 'spool.sqlite3')) as db:
            self.assertEqual([row[0] for row in db.execute('SELECT number FROM files ORDER BY number')], [1, 2, 3])

        # Complete upload and verify results.json is automatically refreshed with URLs and passthrough IDs.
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

    def test_contract_retry_failed_rejects_running_and_pre_render_failures(self):
        self.add_artwork('first', 'shirt', 'sku-01', 'red')
        self.add_artwork('second', 'frame', 'sku-02', 'blue')
        plan = self.plan()

        # 1. Running batch must reject retry_failed cleanly.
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
            self.until(lambda: self.service.queue.jobs[-1]['status'] == 'done')

        # 2. Failed before any item ran (changed PSD) has 0 item-level failures -> reject retry_failed.
        self.service.queue.command('hold')
        failed_pre = batch_contract.submit_batch(self.service, plan['plan_id'], 'reject-prerender')['batch_id']
        (self.root / 'frame.psd').write_bytes(b'modified-before-start')
        self.service.queue.command('start')
        self.until(lambda: self.service.queue.jobs[-1]['status'] == 'failed')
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


if __name__ == '__main__':
    unittest.main()

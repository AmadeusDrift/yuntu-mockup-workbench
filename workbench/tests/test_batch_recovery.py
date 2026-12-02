import csv
import http.client
import json
import sqlite3
import tempfile
import threading
import time
import unittest
import uuid
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from PIL import Image
import catalog
import compatibility
import engine
import parallel_batch
from nas_spool import Ledger
from server import create_server
import test_export_rules as fixtures


class ProductionRecoveryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.manifest, self.source, self.output, self.settings = fixtures.make_batch(self.root, ('art01.png','art02.png','art03.png'))
        self.app = fixtures.ExportRuleTests.batch_service(self.root)
        self.bad = self.source / 'art02.png'
        self.bad.write_bytes(b'broken image')
        self.data = dict(ids=['a'], input=str(self.source), output=str(self.output), settings=self.settings)

    def wait(self):
        deadline = time.monotonic() + 12
        while time.monotonic() < deadline:
            with self.app.lock:
                if self.app.control is None:
                    return
            time.sleep(.01)
        self.fail(str(self.app.task))

    @staticmethod
    def stamps(paths):
        return {path:(path.stat().st_mtime_ns, path.read_bytes()) for path in paths}

    def register_sources(self):
        for template in self.app.templates:
            path = self.root / (template['name'] + '.psd')
            path.write_bytes(template['name'].encode())
            sig = catalog.fingerprint(path)
            template.update(path=str(path), signature=sig, digest=sig['sha256'])
            template['compatibility'] = compatibility.report(template, [])

    def test_preflight_finds_independent_faults_filters_scenes_and_leaves_no_state(self):
        self.register_sources()
        first, second = self.app.templates
        first['compatibility'] = compatibility.report(first, [
            dict(scene='1', scene_name='1', layer='1/Ink', message='已忽略的问题'),
            dict(scene='2', scene_name='2', layer='2/Fold', message='应展示的问题')])
        Path(second['path']).unlink()
        Image.new('RGBA',(20,20),(3,2,1,0)).save(self.source/'transparent.png')
        with patch.object(self.app, 'manifest', side_effect=AssertionError('preflight compiled a PSD')):
            report = self.app.preflight(dict(self.data, ids=['a','b'], scene_selection={'a':['2']}, output=str(self.source)))
        self.assertFalse(report['ok'])
        self.assertEqual(report['counts'], dict(templates=2, artworks=4, scenes=4, images=16))
        self.assertEqual(report['errorCount'], 5, report)
        self.assertTrue(all(row['action'] for row in report['issues']))
        messages = str(report['issues'])
        for text in ('2/Fold','应展示的问题','Beta','art02.png','transparent.png','输出目录'):
            self.assertIn(text, messages)
        self.assertNotIn('已忽略的问题', messages)
        self.assertEqual(self.app.history, [])
        self.assertFalse(self.app.queue.jobs)
        self.assertIsNone(self.app.control)
        self.assertFalse(list(self.output.iterdir()))

    def test_ready_preflight_honors_selected_sources_limit_and_actual_naming(self):
        self.register_sources()
        selected = [str(self.source/'art01.png'), str(self.source/'art03.png')]
        settings = dict(self.settings, export_scope='selected', selected_artworks=selected)
        result = self.app.preflight(dict(self.data, settings=settings, limit=1))
        self.assertTrue(result['ok'], result)
        self.assertEqual(result['counts']['images'], 3)
        bad = dict(settings, naming=dict(folder='duplicate', image='{scene}'))
        result = self.app.preflight(dict(self.data, settings=bad))
        self.assertFalse(result['ok'])
        self.assertIn('重名', str(result['issues']))

    def test_scoped_accessory_preflight_reads_real_alpha_and_honors_scene_selection(self):
        self.register_sources()
        template = self.app.templates[0]
        key = f"a/{template['digest']}/2"
        template['compatibility']['scene_quality'] = {'2':dict(acrylic=True, chain=False, stake=True)}
        art = self.source/'art01.png'
        settings = dict(self.settings, export_scope='selected', selected_artworks=[str(art)],
                        artwork_scene_placements={str(art):{key:{'acrylic':True}}})
        data = dict(self.data, settings=settings, scene_selection={'a':['2']})
        report = self.app.preflight(data)
        self.assertEqual(report['errorCount'], 1)
        self.assertIn('透明背景', report['issues'][0]['message'])
        self.assertIn('Alpha / 2 / art01.png', report['issues'][0]['subject'])
        self.assertTrue(self.app.preflight(dict(data, scene_selection={'a':['1']}))['ok'])
        image = Image.new('RGBA', (20,20), (20,30,40,0))
        image.putpixel((5,5),(20,30,40,255))
        image.save(art)
        self.assertTrue(self.app.preflight(data)['ok'])
        settings['artwork_scene_placements'][str(art)][key]['match_hanging'] = True
        self.assertIn('不能同时开启', self.app.preflight(data)['issues'][0]['message'])

    def test_current_cached_manifest_avoids_audit_when_catalog_report_is_missing(self):
        from cache import cache_key
        self.register_sources()
        template = self.app.templates[0]
        template.pop('compatibility')
        folder = self.app.cache.root/cache_key(template)
        folder.mkdir()
        cached = json.loads(self.manifest.read_bytes()) | {'source_digest':template['digest']}
        engine.write_json(folder/'template.json', cached)
        settings = dict(self.settings, export_scope='selected', selected_artworks=[str(self.source/'art01.png')])
        with patch.object(catalog, 'audit', side_effect=AssertionError('an existing cache was recompiled')):
            self.assertTrue(self.app.preflight(dict(self.data, settings=settings))['ok'])

    def test_history_recovers_only_failed_original_numbers_and_single_csv_rows(self):
        self.app.batch(['a'], self.source, self.output, self.settings)
        self.wait()
        entry, = self.app.history
        self.assertEqual(entry['status'], '部分失败')
        self.assertEqual(entry['failure_samples'][0]['source'], self.bad.name)
        directory = Path(entry['path'])
        state_file = directory/'运行状态.json'
        saved_identity = json.loads(state_file.read_bytes())['identity']
        fixed = self.stamps(directory.glob('*/*.png'))
        # A new earlier-sorting source and a missing successful source must not change the retry set.
        Image.new('RGB',(24,24),'red').save(self.source/'000.png')
        (self.source/'art01.png').unlink()
        original = parallel_batch.prepare_product
        with patch.object(parallel_batch, 'prepare_product', wraps=original) as prepare:
            self.app.retry_failed(str(directory))
            self.wait()
        self.assertEqual([call.args[1].name for call in prepare.call_args_list], ['art02.png'])
        self.assertEqual(self.app.history[0]['counts'], {'success':2,'failed':1})
        Image.new('RGB',(24,24),'yellow').save(self.bad)
        with patch.object(parallel_batch, 'prepare_product', wraps=original) as prepare:
            self.app.retry_failed(str(directory))
            self.wait()
        self.assertEqual([call.args[1].name for call in prepare.call_args_list], ['art02.png'])
        self.assertEqual(self.stamps(fixed), fixed)
        self.assertEqual(self.app.history[0]['status'], '已完成')
        self.assertEqual(self.app.history[0]['counts'], {'success':3,'failed':0})
        self.assertEqual(len(self.app.history), 1)
        state = json.loads(state_file.read_bytes())
        self.assertEqual(state['identity'], saved_identity)
        self.assertEqual(Path(state['records']['art02.png']['outputs'][0]).parts, ('002','01.png'))
        self.assertEqual(state['records']['art02.png']['input_signature'], list(parallel_batch.signature(self.bad)))
        with (directory/'处理记录.csv').open(encoding='utf-8-sig', newline='') as rows:
            self.assertEqual([row[:2] for row in list(csv.reader(rows))[1:]],
                             [[f'art{i:02}.png','成功'] for i in (1,2,3)])
        with self.assertRaisesRegex(ValueError, '没有可'):
            self.app.retry_failed(str(directory))

    def test_flat_multitemplate_retry_preserves_global_numbers_and_accepts_normal_resume(self):
        settings = dict(self.settings, output_layout='flat')
        self.app.batch(['a','b'], self.source, self.output, settings)
        self.wait()
        path = Path(self.app.history[0]['path'])
        before = self.stamps(path.glob('*.png'))
        self.assertEqual(len(before), 12)
        Image.new('RGB',(18,18),'white').save(self.bad)
        self.app.retry_failed(str(path))
        self.wait()
        self.assertEqual(self.app.history[0]['counts'], dict(success=6, failed=0))
        self.assertEqual(self.stamps(before), before)
        self.assertEqual({int(p.stem) for p in path.glob('*.png')}, set(range(1,19)))
        self.app.resume(str(path))
        self.wait()
        self.assertEqual(self.app.task['status'], 'done', self.app.task['error'])
        self.assertEqual(self.stamps(before), before)

    def test_flat_retry_does_not_open_a_completed_templates_psd(self):
        Image.new('RGB',(24,24),'white').save(self.bad)
        original = parallel_batch.prepare_product
        def fail_one(renderer, source, *args, **kwargs):
            if renderer.path.parent.name.startswith('b') and source.name == self.bad.name:
                raise ValueError('temporary failure')
            return original(renderer, source, *args, **kwargs)
        with patch.object(parallel_batch, 'prepare_product', fail_one):
            self.app.batch(['a','b'], self.source, self.output, dict(self.settings, output_layout='flat'))
            self.wait()
        entry = self.app.history[0]
        self.assertEqual(entry['counts'], dict(success=5, failed=1))
        lookup = self.app.batch_manifest
        def verified(template, digest):
            if template['id'] == 'a':
                raise AssertionError('the completed template was reopened')
            return lookup(template, digest)
        with patch.object(self.app, 'batch_manifest', verified):
            self.app.retry_failed(entry['path'])
            self.wait()
        self.assertEqual(self.app.history[0]['counts'], dict(success=6, failed=0))

    def test_queue_recovers_original_job_and_preserves_unrelated_files(self):
        self.settings.update(output_layout='flat')
        job_id = self.app.queue.add(dict(self.data, request_id=str(uuid.uuid4())))['id']
        self.app.queue.command('start')
        self.wait()
        self.assertEqual(self.app.queue.summary()['jobs'][0]['retryFailedCount'], 1)
        path = Path(self.app.history[0]['path'])
        conflict = path/'4.png'
        conflict.write_bytes(b'a separate output')
        Image.new('RGB',(18,18),'white').save(self.bad)
        with self.assertRaisesRegex(ValueError, '没有可'):
            self.app.queue.command('retry_failed', 'unknown')
        self.app.queue.command('retry_failed', job_id)
        self.wait()
        self.assertEqual(conflict.read_bytes(), b'a separate output')
        self.assertEqual(self.app.queue.jobs[0]['status'], 'partial')
        self.assertIn('已有同名', self.app.history[0]['failure_samples'][0]['error'])
        conflict.unlink()
        self.app.retry_failed(str(path))
        self.wait()
        self.assertEqual([(j['id'], j['status']) for j in self.app.queue.jobs], [(job_id, 'done')])
        self.assertNotIn('retryFailedCount', self.app.queue.summary()['jobs'][0])

    def test_restart_recovers_flat_failures_from_journal_without_changing_history_input(self):
        self.settings.update(output_layout='flat')
        job = self.app.queue.add(dict(self.data, request_id=str(uuid.uuid4())))['id']
        self.app.queue.command('start')
        self.wait()
        entry = self.app.history[0]
        path = Path(entry['path'])
        shard = path/'.套图批次'/'1'
        checkpoint = json.loads((shard/'运行状态.json').read_bytes())
        failed = checkpoint['records'].pop(self.bad.name)
        engine.write_json(shard/'运行状态.json', checkpoint)
        journal = shard/parallel_batch.JOURNAL
        journal.write_bytes((json.dumps(dict(name=self.bad.name, record=failed))+'\n').encode() + b'incomplete')
        self.app.save('history.json', [dict(entry, status='运行中', counts={'success':0,'failed':0}, failure_samples=[])])
        self.app.save('task-queue.json', [dict(self.app.queue.jobs[0], status='running')])
        self.app = fixtures.ExportRuleTests.batch_service(self.root)
        self.assertEqual(self.app.queue.jobs[0]['status'], 'interrupted')
        self.assertEqual(self.app.history[0]['counts'], {'success':2, 'failed':1})
        self.assertTrue(journal.read_bytes().endswith(b'incomplete'))
        Image.new('RGB',(20,20),'red').save(self.bad)
        self.app.queue.command('retry_failed', job)
        self.wait()
        self.assertEqual(self.app.queue.jobs[0]['status'], 'done')
        self.assertEqual(self.app.history[0]['counts'], {'success':3, 'failed':0})
        self.assertEqual(journal.read_bytes(), b'')

    def test_unattempted_sources_and_success_callbacks_stay_out_of_failed_only_run(self):
        control = engine.Control()
        def stop_after_two(n, total, *rest):
            if n == 2:
                control.stop.set()
        path, state = engine.batch(self.manifest, self.source, self.output, self.settings,
                                   workers=1, control=control, progress=stop_after_two)
        self.assertEqual(set(state['records']), {'art01.png','art02.png'})
        Image.new('RGB',(30,30),'blue').save(self.bad)
        published = []
        _, state = engine.batch(self.manifest, self.source, self.output, self.settings, workers=1,
                                resume=path, failed_only=True, on_product=lambda key,*a,**kw: published.append(key))
        self.assertEqual(published, ['art02.png'])
        self.assertEqual(state['status'], '已停止')
        self.assertNotIn('art03.png', state['records'])
        fixed = self.stamps(path.glob('*/*.png'))
        _, state = engine.batch(self.manifest, self.source, self.output, self.settings, resume=path)
        self.assertEqual(state['status'], '已完成')
        self.assertEqual(self.stamps(fixed), fixed)

    def test_interrupted_retry_journal_keeps_unfinished_publication_retryable(self):
        path, initial = engine.batch(self.manifest, self.source, self.output, self.settings)
        Image.new('RGB',(28,28),'blue').save(self.bad)
        success = parallel_batch.append_record
        def interrupted(stream, key, row):
            if key == 'art02.png' and row['status'] == '成功':
                raise parallel_batch.ProgressWriteError('simulated disk interruption after publication')
            return success(stream, key, row)
        with patch.object(parallel_batch, 'append_record', interrupted):
            with self.assertRaises(parallel_batch.ProgressWriteError):
                engine.batch(self.manifest, self.source, self.output, self.settings, resume=path, failed_only=True)
        interrupted_state = json.loads((path/'运行状态.json').read_bytes())
        self.assertEqual(interrupted_state['records']['art02.png']['status'], '失败')
        fixed = self.stamps(path.glob('*/*.png'))
        _, recovered = engine.batch(self.manifest, self.source, self.output, self.settings, resume=path, failed_only=True)
        self.assertEqual(recovered['records']['art02.png']['status'], '成功')
        self.assertEqual(self.stamps(fixed), fixed)

    def test_cloud_reuses_export_and_ledger_and_only_registers_new_products(self):
        original = Ledger.product
        calls = []
        def product(ledger, record, names, rows, **kwargs):
            calls.append(list(kwargs['numbers']))
            return original(ledger, record, names, rows, **kwargs)
        with patch.object(self.app.cloud, 'schedule'), patch.object(Ledger, 'product', product):
            ident = self.app.batch(['a'], self.source, self.output, self.settings, cloud={'product':'test'})['cloudId']
            self.wait()
            self.assertEqual(self.app.cloud.jobs[ident]['render'], 'interrupted')
            path = self.app.history[0]['path']
            db_path = self.app.cloud.root/ident/'spool.sqlite3'
            with closing(sqlite3.connect(db_path)) as db:
                before = db.execute('SELECT number,sha,modified FROM files ORDER BY number').fetchall()
            self.assertEqual([r[0] for r in before], [1,2,3,7,8,9])
            Image.new('RGB',(20,20),'red').save(self.bad)
            calls.clear()
            self.assertEqual(self.app.retry_failed(path)['cloudId'], ident)
            self.wait()
        self.assertEqual(self.app.task['status'], 'done', self.app.task['error'])
        self.assertEqual(calls, [[4,5,6]])
        self.assertEqual(set(self.app.cloud.jobs), {ident})
        self.assertEqual(self.app.cloud.jobs[ident]['render'], 'complete')
        with closing(sqlite3.connect(db_path)) as db:
            after = db.execute('SELECT number,sha,modified FROM files ORDER BY number').fetchall()
            arrivals = db.execute('SELECT COUNT(*) FROM cloud_arrivals').fetchone()[0]
        self.assertEqual([r for r in after if r[0] not in (4,5,6)], before)
        self.assertEqual(arrivals, 9)

    def test_api_guards_trust_and_record_identity(self):
        server = create_server(self.app)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        def post(route, body, headers=None):
            conn = http.client.HTTPConnection('127.0.0.1', server.server_port, timeout=3)
            try:
                conn.request('POST', route, json.dumps(body), headers or {})
                response = conn.getresponse()
                return response.status, json.loads(response.read())
            finally:
                conn.close()
        route = '/api/batch/retry-failed'
        self.assertEqual(post(route, {'path':str(self.output)})[0], 403)
        headers = {'X-Workbench':'1'}
        self.assertEqual(post(route, {'path':str(self.output)}, headers|{'Origin':'http://untrusted.local'})[0], 403)
        self.assertEqual(post(route, {'path':str(self.output), 'files':['art01.png']}, headers)[0], 400)
        status, result = post(route, {'path':str(self.output)}, headers)
        self.assertEqual(status, 400)
        self.assertIn('不在本机记录', result['error'])
        self.register_sources()
        status, result = post('/api/batch/preflight', self.data, headers)
        self.assertEqual(status, 200)
        self.assertFalse(result['ok'])

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import http.client
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import threading
import time
import unittest
import uuid
from unittest.mock import patch

from PIL import Image
import batch_delete
import engine
import test_export_rules as fixtures
from server import create_server
from service import Service


class LocalDeletionTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        _, self.source, self.output, self.settings = fixtures.make_batch(self.root, ('first.png','second.png'))
        self.app = fixtures.ExportRuleTests.batch_service(self.root)
        self.clean = self.app.batch_cleanup

    def wait(self):
        deadline = time.monotonic() + 12
        while time.monotonic() < deadline:
            with self.app.lock:
                if self.app.control is None:
                    return
            time.sleep(.01)
        self.fail(str(self.app.task))

    def batch(self, ids=('a',), **kwargs):
        self.app.batch(list(ids), self.source, self.output, self.settings, **kwargs)
        self.wait()
        return Path(self.app.history[0]['path'])

    def confirm(self, report):
        return self.clean.delete(report['path'], report['token'])

    def test_multiple_templates_scope_replacement_and_other_files(self):
        other = self.batch()
        group = self.batch(('a','b'))
        protected = set(other.rglob('*.png')) | set(self.source.glob('*'))
        extras = group / 'notes.txt'
        extras.write_bytes(b'keep')
        original = sorted(group.rglob('*.png'))[0]
        saved = original.stat()
        before = self.clean.preview(str(group))
        self.assertEqual((before['historyCount'], before['deleteCount'], before['keepCount']), (2,12,1), before)
        swap = original.with_suffix('.swap')
        swap.write_bytes(original.read_bytes())
        os.utime(swap, ns=(saved.st_atime_ns, saved.st_mtime_ns))
        os.replace(swap, original)
        with self.assertRaisesRegex(ValueError, '重新预览'):
            self.confirm(before)
        report = self.clean.preview(str(group))
        self.assertEqual((report['deleteCount'],report['keepCount']), (11,2), report)
        with self.assertRaisesRegex(ValueError, '重新预览'):
            self.clean.delete(str(other), report['token'])
        reply = self.confirm(report)
        self.assertEqual(reply['deletedCount'],11)
        self.assertEqual(self.confirm(report), reply)
        self.assertEqual(self.app.task['results'], [])
        self.assertEqual({e['path'] for e in self.app.history}, {str(other)})
        self.assertTrue(all(p.is_file() for p in protected | {original,extras}))
        reopened = Service(self.app.root)
        self.assertEqual(reopened.batch_cleanup.delete(str(group), report['token']), reply)
        self.assertEqual(len(reopened.history),1)

    def test_flat_legacy_and_tampering_never_authorize_foreign_paths(self):
        self.settings.update(output_layout='flat', flat_naming='{artwork}_{template}_{scene}')
        group = self.batch(('a','b'))
        self.assertEqual(self.clean.preview(str(group))['deleteCount'],12)
        metadata = group / batch_delete.FLAT
        first, second = (metadata / str(i) / batch_delete.STATE for i in (1,2))
        data = json.loads(first.read_bytes())
        for row in data['records'].values():
            row.pop('local_proof')
            row['outputs'].append(str(self.source / 'first.png'))
        engine.write_json(first,data)
        data = json.loads(second.read_bytes())
        row = next(iter(data['records'].values()))
        row['outputs'][0] = '../source.png'
        engine.write_json(second,data)
        report = self.clean.preview(str(group))
        self.assertEqual((report['deleteCount'], report['keepCount']), (3,9), report)
        self.confirm(report)
        self.assertEqual(len(list(group.glob('*.png'))),9)
        self.assertTrue(all(p.is_file() for p in self.source.glob('*')))

    def test_failed_mid_delete_is_stopped_after_restart_and_can_finish(self):
        ident = str(uuid.uuid4())
        self.app.queue.add(dict(ids=['a'], input=str(self.source), output=str(self.output), settings=self.settings,
                                request_id=ident, auto_start=True))
        self.wait()
        group = self.app.history[0]['path']
        initial = self.clean.preview('queue:' + ident)
        self.assertEqual(initial['deleteCount'],6)
        original = batch_delete.Pinned.dispose
        attempts = []
        def fail_second(pin):
            attempts.append(pin.path)
            if len(attempts) == 2:
                raise OSError('simulated open handle')
            return original(pin)
        with patch.object(batch_delete.Pinned, 'dispose', fail_second):
            with self.assertRaisesRegex(ValueError, '重新预览'):
                self.confirm(initial)
        reopened = Service(self.app.root)
        self.assertEqual(reopened.queue.summary()['jobs'], [])
        for action, message in [(lambda: reopened.resume(group),'停用'),
                                (lambda: reopened.queue.command('retry', ident),'移除')]:
            with self.assertRaisesRegex(ValueError, message):
                action()
        recomputed = reopened.batch_cleanup.preview(group)
        self.assertEqual((recomputed['deleteCount'],recomputed['missingCount']), (5,1))
        reopened.batch_cleanup.delete(group, recomputed['token'])
        self.assertFalse(reopened.history)
        self.assertFalse(list(Path(group).rglob('*.png')))
        self.assertEqual(reopened.queue.add(dict(request_id=ident)), {'id':ident})

    def test_cloud_partial_legacy_ledger_counts_confirmed_and_cancels_all_retries(self):
        (self.source / 'second.png').write_bytes(b'invalid')
        with patch.object(self.app.cloud, 'schedule'), patch.object(self.app.cloud, '_call', side_effect=AssertionError):
            ident = self.app.batch(['a'], self.source, self.output, self.settings, cloud={'product':'test'})['cloudId']
            self.wait()
            group = Path(self.app.history[0]['path'])
            state = group / batch_delete.STATE
            raw = json.loads(state.read_bytes())
            for row in raw['records'].values():
                row.pop('local_ids',None)
                row.pop('local_proof',None)
            engine.write_json(state,raw)
            workbook = group / '产品图片链接.xlsx'
            workbook.write_bytes(b'preserve links')
            self.app.cloud.update(ident, confirmed=2, upload='retrying', workbookPath=str(workbook))
            timer = threading.Timer(600, lambda: self.fail('retried removed cloud job'))
            self.app.cloud.retry_timers[ident] = timer
            self.app.cloud.waiting.append(ident)
            self.app.cloud.active = ident
            with self.assertRaisesRegex(ValueError,'暂停上传'):
                self.clean.preview(str(group))
            self.app.cloud.active = None
            report = self.clean.preview('cloud:'+ident)
            self.assertEqual((report['deleteCount'],report['keepCount'],report['uploadedCount']), (3,1,2), report)
            self.confirm(report)
            self.assertNotIn(ident,self.app.cloud.retry_timers)
            self.assertNotIn(ident,self.app.cloud.waiting)
            self.assertTrue(timer.finished.is_set())
            self.assertTrue(workbook.is_file())
            self.assertFalse(list(group.rglob('*.jpg')))
            with patch('cloud_export.CloudExports._transfer', side_effect=AssertionError):
                reopened = Service(self.app.root)
            self.assertNotIn(ident,reopened.cloud.jobs)
            self.assertTrue((reopened.cloud.root / ident / 'spool.sqlite3').is_file())

    def test_links_and_missing_files_preserved(self):
        group = self.batch()
        first, second, *_ = sorted(group.rglob('*.png'))
        linked = self.root / 'separate-hard-link.png'
        os.link(first, linked)
        second.unlink()
        report = self.clean.preview(str(group))
        self.assertEqual((report['deleteCount'],report['keepCount'],report['missingCount']),(4,1,1), report)
        self.confirm(report)
        self.assertTrue(first.exists() and linked.exists())

    def test_pending_without_history_and_running_render(self):
        ident = str(uuid.uuid4())
        self.app.queue.add(dict(ids=['a'], input=str(self.source), output=str(self.output), settings=self.settings,
                                request_id=ident))
        report = self.clean.preview('queue:'+ident)
        self.assertEqual((report['historyCount'],report['deleteCount']), (0,0))
        self.confirm(report)
        self.assertFalse(self.app.queue.summary()['jobs'])
        group = self.batch()
        self.app.control = engine.Control()
        try:
            with self.assertRaisesRegex(ValueError,'请先停止并保存进度'):
                self.clean.preview(str(group))
        finally:
            self.app.control = None

    def test_repaired_cloud_reuses_foreign_file_keeps_workbook_and_does_not_own_that_file(self):
        bad = self.source / 'second.png'
        bad.write_bytes(b'invalid')
        with patch.object(self.app.cloud, 'schedule'), patch.object(self.app.cloud, '_call', side_effect=AssertionError):
            ident = self.app.batch(['a'], self.source, self.output, self.settings, cloud={'product':'test'})['cloudId']
            self.wait()
            group = Path(self.app.history[0]['path'])
            first = group / '001' / '01.jpg'
            user_file = group / '002' / '01.jpg'
            user_file.parent.mkdir()
            user_file.write_bytes(first.read_bytes())
            Image.new('RGB',(24,24),'green').save(bad)
            self.app.retry_failed(str(group))
            self.wait()
            self.assertEqual(self.app.task['status'],'done',self.app.task)
            folder = self.app.cloud.root / ident
            with closing(sqlite3.connect(folder / 'spool.sqlite3')) as db:
                self.assertEqual(db.execute('SELECT number FROM cloud_ownership WHERE published=0').fetchall(),[(4,)])
            # Simulate the native uploader's completed receipt entirely on disk.
            items = json.loads((folder / 'items.json').read_bytes())
            receipt = [dict(item, number=i,fileId='image_'+str(i),url=self.app.cloud.api+'/img/image_'+str(i))
                       for i,item in enumerate(items,1)]
            engine.write_json(folder / 'urls.json', dict(exportId=ident,rows=receipt))
            self.app.cloud._write_workbook(ident,folder)
            workbook = Path(self.app.cloud.jobs[ident]['workbookPath'])
            self.assertTrue(workbook.read_bytes().startswith(b'PK'))
            state = group / batch_delete.STATE
            data = json.loads(state.read_bytes())
            for row in data['records'].values():
                row.pop('local_proof',None)
            engine.write_json(state,data)
            report = self.clean.preview(str(group))
            self.assertEqual((report['deleteCount'],report['keepCount'],report['uploadedCount']),(5,2,6),report)
            self.confirm(report)
            self.assertEqual(list(group.rglob('*.jpg')),[user_file])
            self.assertTrue(workbook.is_file())
            self.assertEqual(json.loads((folder / 'urls.json').read_bytes())['rows'],receipt)

    def test_junction_does_not_expose_outside_files_for_deletion(self):
        import _winapi
        group = self.batch()
        foreign = self.root / 'separate-products'
        (group / '001').rename(foreign)
        _winapi.CreateJunction(str(foreign),str(group/'001'))
        try:
            report = self.clean.preview(str(group))
            self.assertEqual((report['deleteCount'],report['keepCount'],report['missingCount']),(3,1,0),report)
            self.assertIn('链接',report['retainedExamples'][0]['reason'])
            self.confirm(report)
            self.assertEqual(len(list(foreign.glob('*.png'))),3)
            self.assertTrue((group/'001').is_junction())
        finally:
            (group/'001').rmdir()

    def test_hashing_and_file_removal_leave_progress_unlocked_and_recheck_identity(self):
        group = str(self.batch())
        target = next(Path(group).rglob('*.png'))
        real = batch_delete._verified_file
        for stage in ('preview','confirm-during-hash','confirm-during-delete'):
            report = self.clean.preview(group)
            reached, release = threading.Event(), threading.Event()
            def blocked(file, ids, digest, *, delete=False):
                if delete == (stage == 'confirm-during-delete') and not reached.is_set():
                    reached.set()
                    if not release.wait(5):
                        raise AssertionError('unrelated progress blocked by cleanup')
                return real(file,ids,digest,delete=delete)
            with patch.object(batch_delete,'_verified_file',blocked), ThreadPoolExecutor(max_workers=3) as pool:
                work = pool.submit(self.clean.preview,group) if stage == 'preview' else pool.submit(self.confirm,report)
                try:
                    self.assertTrue(reached.wait(3))
                    self.assertIn('task',pool.submit(self.app.progress_state).result(timeout=1))
                    if stage == 'confirm-during-hash':
                        with self.app.lock:
                            self.app.preferences['input'] = str(target.parent)
                    if stage == 'confirm-during-delete':
                        duplicate = pool.submit(self.confirm,report)
                        with self.assertRaisesRegex(ValueError,'正在清理'):
                            self.clean.require_input_available(target.parent)
                finally:
                    release.set()
                if stage == 'confirm-during-hash':
                    with self.assertRaisesRegex(ValueError,'重新预览'):
                        work.result(timeout=3)
                    self.app.preferences['input'] = ''
                    self.assertTrue(target.is_file())
                else:
                    reply = work.result(timeout=3)
                    if stage == 'confirm-during-delete':
                        self.assertEqual(duplicate.result(timeout=3),reply)

    def test_http_delete_rejects_unknown_paths_extra_fields_and_cross_origin(self):
        group = str(self.batch())
        server = create_server(self.app)
        thread = threading.Thread(target=server.serve_forever,daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        def post(suffix,body,headers):
            conn = http.client.HTTPConnection('127.0.0.1',server.server_port,timeout=4)
            try:
                conn.request('POST','/api/batch/'+suffix,json.dumps(body),headers)
                reply = conn.getresponse()
                return reply.status,json.loads(reply.read())
            finally:
                conn.close()
        local = {'X-Workbench':'1'}
        self.assertEqual(post('delete-preview',{'path':group},{})[0],403)
        status,report = post('delete-preview',{'path':group},local)
        self.assertEqual((status,report['deleteCount']),(200,6))
        body = dict(path=group,token=report['token'])
        self.assertEqual(post('delete',body,local|{'Origin':'http://untrusted.local'})[0],403)
        self.assertEqual(post('delete',body|{'files':[str(self.source)]},local)[0],400)
        self.assertEqual(post('delete',body|{'token':'0'*64},local)[0],400)
        self.assertEqual(post('delete',body|{'path':str(self.source)},local)[0],400)
        self.assertEqual(len(list(Path(group).rglob('*.png'))),6)
        self.assertEqual(post('delete',body,local)[0],200)

import hashlib
import json
import tempfile
import threading
import time
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

from service import Service
import test_export_rules as fixtures


class NasExportTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        _, self.source, self.output, self.settings = fixtures.make_batch(self.root, ('flower.png', 'leaf.png'))
        self.share = self.root / 'share'
        for name in ('incoming/成品/Peter', 'incoming/导出请求', 'results/按请求'):
            (self.share / name).mkdir(parents=True)
        self.app = fixtures.ExportRuleTests.batch_service(self.root)
        self.app.nas.share = self.share
        self.app.nas.poll_interval = 0.05
        self.addCleanup(self.app.nas.shutdown)
        self.options = dict(operatorId='peter', product='帆布画', parentDirectory='Peter/方形/晚批')

    def start(self, **kwargs):
        return self.app.batch(['a'], self.source, '', self.settings, nas=self.options, **kwargs)['exportId']

    def wait(self):
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            with self.app.lock:
                if self.app.control is None and not self.app.queue.running and not self.app.nas.uploading:
                    return
            time.sleep(.01)
        self.fail(str(self.app.task))

    def request(self, ident):
        return self.share / 'incoming/导出请求/peter' / (ident + '.json')

    def enqueue(self, **changes):
        body = dict(request_id=str(uuid.uuid4()), ids=['a'], input=str(self.source),
                    settings=self.settings, nas=self.options)
        body.update(changes)
        job = self.app.queue.add(body)
        self.assertEqual(self.app.queue.add(body), job)
        return job

    def result(self, ident, payload):
        folder = self.share / 'results/按请求/peter' / ident
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / 'urls.json'
        path.write_text(json.dumps(payload), encoding='utf-8')
        return folder

    def make_ready(self, ident, *, verified_at=None, url_start=0):
        raw = self.request(ident).read_bytes()
        result = json.loads(raw)
        for i, item in enumerate(result['items']):
            item['url'] = f'https://images.htcerp.app/asset/v2/{i + url_start:032x}.jpg'
        workbook = b'workbook bytes from the NAS'
        result.update(status='ready', manifestSha256=hashlib.sha256(raw).hexdigest(),
                      workbook=dict(file=f'urls-{ident}.xlsx', sha256=hashlib.sha256(workbook).hexdigest()))
        if verified_at is not None:
            result['verifiedAt'] = verified_at
        folder = self.result(ident, result)
        (folder / result['workbook']['file']).write_bytes(workbook)
        return result, folder

    def until(self, condition, message):
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            if condition():
                return
            time.sleep(.01)
        self.fail(message)

    def test_new_jpeg_skips_readback_but_existing_conflicts_and_seals_are_verified(self):
        import nas_protocol as smb
        source = self.root / 'source.jpg'
        data = b'\xff\xd8' + b'x' * 4096 + b'\xff\xd9'
        source.write_bytes(data)
        target = self.share / 'new.jpg'
        checksum = hashlib.sha256(data).hexdigest()
        with patch.object(smb, 'file_hash', wraps=smb.file_hash) as reads:
            smb.publish_jpeg(target, source, checksum, reserved=True)
            self.assertEqual(reads.call_count, 0)
            smb.publish_jpeg(target, source, checksum, reserved=True)
            self.assertEqual([call.args[0] for call in reads.call_args_list], [target])
            target.write_bytes(b'existing different content')
            reads.reset_mock()
            with self.assertRaises(smb.DestinationConflict):
                smb.publish_jpeg(target, source, checksum, reserved=True)
            self.assertEqual([call.args[0] for call in reads.call_args_list], [target])
            self.assertEqual(target.read_bytes(), b'existing different content')
            for filename, write in [
                ('legacy.jpg', lambda path: smb.publish_jpeg(path, source, checksum, reserved=False)),
                ('manifest.json', lambda path: smb.publish(path, checksum, lambda f: f.write(data), lambda: None)),
            ]:
                reads.reset_mock()
                path = self.share / filename
                write(path)
                self.assertEqual([c.args[0].name for c in reads.call_args_list], [filename+'.part', filename])
        source.write_bytes(b'\xff\xd8different image\xff\xd9')
        with self.assertRaisesRegex(ValueError, '哈希'):
            smb.publish_jpeg(self.share/'swapped.jpg', source, checksum, reserved=True)
        self.assertFalse((self.share/'swapped.jpg').exists())

    def test_rename_race_and_lost_acknowledgement_verify_the_final_image(self):
        import nas_protocol as smb
        source = self.root / 'source.jpg'
        data = b'\xff\xd8' + b'original bytes' + b'\xff\xd9'
        source.write_bytes(data)
        checksum = hashlib.sha256(data).hexdigest()
        move_name = 'rename' if smb.os.name == 'nt' else 'link'
        real_move = getattr(smb.os, move_name)
        for case in ('same', 'foreign', 'lost_ack'):
            target = self.share / (case + '.jpg')
            def race(src, dst):
                if case == 'lost_ack':
                    real_move(src, dst)
                    raise ConnectionResetError('rename reply lost')
                dst.write_bytes(data if case == 'same' else b'foreign')
                raise FileExistsError(str(dst))
            with patch.object(smb.os, move_name, race), patch.object(smb, 'file_hash', wraps=smb.file_hash) as reads:
                if case == 'foreign':
                    with self.assertRaises(smb.DestinationConflict):
                        smb.publish_jpeg(target, source, checksum, reserved=True)
                else:
                    smb.publish_jpeg(target, source, checksum, reserved=True)
                self.assertEqual([call.args[0] for call in reads.call_args_list], [target])
            self.assertEqual(target.read_bytes(), b'foreign' if case == 'foreign' else data)
            self.assertEqual(list(self.share.glob('*.part')), [])

    def test_local_queue_and_direct_jobs_share_two_image_writers(self):
        import nas_protocol as smb
        from PIL import Image
        first = self.enqueue()['exportId']
        other = self.root / 'second-input'
        other.mkdir()
        Image.new('RGB', (24, 24), 'purple').save(other/'second.png')
        self.app.nas.preferences['groupedOperators'] = ['lily']
        second = self.enqueue(ids=['b'], input=str(other), nas=dict(operatorId='lily', product='帆布画'))['exportId']
        entered, release, lock = threading.Event(), threading.Event(), threading.Lock()
        real = smb.publish_jpeg
        active = peak = 0
        limit = self.app.nas.image_writer_limit
        self.assertGreaterEqual(limit, 4)
        def gated(target, source, expected, *, reserved):
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(peak, active)
                if active == limit:
                    entered.set()
            try:
                if not release.wait(8):
                    raise TimeoutError('test gate')
                return real(target, source, expected, reserved=reserved)
            finally:
                with lock:
                    active -= 1
        with patch.object(smb, 'publish_jpeg', gated):
            self.app.queue.command('start')
            try:
                self.assertTrue(entered.wait(6))
                self.until(lambda: not self.app.queue.running and self.app.control is None, '第二组未完成本机出图')
                info = self.app.nas.status(second)
                self.assertEqual((info['localImageCount'], info['writtenImageCount']), (3, 0))
                self.assertFalse(self.request(first).exists())
                direct = self.start()
                self.until(lambda: self.app.nas.status(direct)['status'] == 'publishing', '单批未开始交付')
                self.assertEqual(peak, limit)
            finally:
                release.set()
            self.wait()
        self.assertEqual(peak, limit)
        for ident, operator, count in [(first, 'peter', 6), (second, 'lily', 3), (direct, 'peter', 6)]:
            info = self.app.nas.status(ident)
            raw = (self.share/'incoming/导出请求'/operator/(ident+'.json')).read_bytes()
            manifest = json.loads(raw)
            self.assertEqual((info['localImageCount'], info['writtenImageCount']), (count, count))
            self.assertEqual([i['slot'] for i in manifest['items']], [1,2,3]*(count//3))
            self.assertEqual(manifest['items'][0]['sku'], '001')
            if ident == second:
                self.assertEqual(manifest['sourceDirectory'].split('/')[1], '帆布画')
            for index, item in enumerate(manifest['items'], 1):
                original = (self.app.nas.root/ident/'images'/f'{index}.jpg').read_bytes()
                image = self.share/'incoming/成品'/manifest['sourceDirectory']/item['file']
                self.assertEqual((image.read_bytes(), hashlib.sha256(original).hexdigest()), (original, item['sha256']))

    def test_pause_drains_inflight_files_and_resumes_the_original_batch(self):
        import nas_protocol as smb
        ident = self.enqueue()['exportId']
        initial = self.app.nas.status(ident)
        both, release, lock = threading.Event(), threading.Event(), threading.Lock()
        called = 0
        real = smb.publish_jpeg
        limit = self.app.nas.image_writer_limit
        def gated(*args, **kwargs):
            nonlocal called
            with lock:
                called += 1
                if called == limit:
                    both.set()
            if not release.wait(8):
                raise TimeoutError('test gate')
            return real(*args, **kwargs)
        with patch.object(smb, 'publish_jpeg', gated):
            self.app.queue.command('start')
            try:
                self.assertTrue(both.wait(6))
                self.app.nas.control_upload(ident, 'pause')
                self.assertFalse(self.request(ident).exists())
            finally:
                release.set()
            self.wait()
        info = self.app.nas.status(ident)
        self.assertEqual((info['status'], info['writtenImageCount'], called), ('upload_paused', limit, limit))
        self.assertFalse(self.request(ident).exists())
        self.app.nas.control_upload(ident, 'resume')
        self.wait()
        result = json.loads(self.request(ident).read_bytes())
        self.assertEqual((result['sourceDirectory'], result['batchId']), (initial['sourceDirectory'], initial['batchId']))

    def test_stopping_staged_stream_waits_for_writes_and_remembers_pending_pause_on_restart(self):
        import nas_protocol as smb
        nas = self.app.nas
        ident = self.enqueue()['exportId']
        send = smb.publish_jpeg
        schedule = nas._schedule
        writing, release = threading.Event(), threading.Event()
        def gated(*args, **kwargs):
            writing.set()
            if not release.wait(7):
                raise TimeoutError('test gate')
            return send(*args, **kwargs)
        with patch.object(nas, '_schedule', side_effect=lambda batch, **kw: schedule(batch, delay=60)), \
                patch.object(smb, 'publish_jpeg', gated):
            self.app.queue.command('start')
            try:
                self.assertTrue(writing.wait(5))
                self.until(lambda: ident in nas.pending_uploads, '本批未排入后台交付队列')
                self.app.command('stop-all')
                info = nas.status(ident)
                self.assertEqual((info['status'], info['pendingUploadAction']), ('settling_upload', 'stopped'))
                self.assertGreater(nas.uploading, 0)
                self.assertFalse(self.request(ident).exists())
            finally:
                release.set()
            self.wait()
        self.assertEqual(nas.status(ident)['status'], 'stopped')
        self.assertNotIn('pendingUploadAction', nas.status(ident))
        self.assertFalse(self.request(ident).exists())
        # This is the last durable state if another Windows process exits before finishing a requested pause.
        nas._set(ident, 'settling_upload', pendingUploadAction='upload_paused')
        nas.shutdown()
        other = Service(self.app.root, nas_root=self.share)
        self.addCleanup(other.nas.shutdown)
        self.assertEqual(other.nas.status(ident)['status'], 'upload_paused')
        other.nas.control_upload(ident, 'resume')
        self.until(self.request(ident).is_file, '继续本批未按原编号提交')
        self.assertEqual(len(json.loads(self.request(ident).read_bytes())['items']), 6)

    def test_partial_write_restart_reuses_spool_and_only_submits_one_request(self):
        import nas_protocol as smb
        original_publish = smb._publish
        ident = self.enqueue()['exportId']
        initial = self.app.nas.status(ident)
        partial = threading.Event()
        def disconnect(target, expected, write, checkpoint, *, fresh_jpeg):
            if target.parent.name == '001' and target.name == '02.jpg' and not partial.is_set():
                def write_half(stream):
                    original = (self.app.nas.root/ident/'images'/'2.jpg').read_bytes()
                    stream.write(original[:len(original)//2])
                    stream.flush()
                    partial.set()
                    raise ConnectionResetError('test disconnect after partial write')
                return original_publish(target, expected, write_half, checkpoint, fresh_jpeg=fresh_jpeg)
            return original_publish(target, expected, write, checkpoint, fresh_jpeg=fresh_jpeg)
        with patch.object(smb, '_publish', disconnect):
            self.app.queue.command('start')
            self.until(lambda: partial.is_set() and self.app.nas.status(ident)['status']=='waiting_connection', '未进入断线等待')
            self.assertFalse(self.request(ident).exists())
            folder = self.share/'incoming/成品'/initial['sourceDirectory']
            self.assertFalse((folder/'001/02.jpg').exists())
            self.assertFalse(list(folder.rglob('*.part')))
            self.app.nas.shutdown()
        saved = sorted(folder.rglob('*.jpg'))
        self.assertTrue(saved)
        stamps = {p:p.stat().st_mtime_ns for p in saved}
        with patch('nas_export.NasExports._render', side_effect=AssertionError('已生成批次被重新渲染')), patch.object(smb, 'file_hash', wraps=smb.file_hash) as reads:
            other = Service(self.app.root, nas_root=self.share)
            self.addCleanup(other.nas.shutdown)
            self.until(lambda: other.nas.uploading == 0, '重启后未恢复上传')
        self.assertCountEqual([c.args[0] for c in reads.call_args_list if c.args[0] in saved], saved)
        self.assertEqual({p:p.stat().st_mtime_ns for p in saved}, stamps)
        raw = self.request(ident).read_bytes()
        result = json.loads(raw)
        self.assertEqual((result['sourceDirectory'], result['batchId']), (initial['sourceDirectory'],initial['batchId']))
        self.assertEqual((other.nas.root/ident/'manifest.json').read_bytes(), raw)
        self.assertEqual(list(self.request(ident).parent.glob('*.json')), [self.request(ident)])
        self.make_ready(ident)
        self.assertEqual(other.nas.status(ident)['status'], 'ready')

    def test_connection_retries_automatically_without_rerendering(self):
        import nas_protocol as smb
        self.app.nas.reconnect_interval = .05
        ident = self.enqueue()['exportId']
        real = smb.publish_jpeg
        failed_once = threading.Event()
        def temporary_outage(target, source, expected, *, reserved):
            if source.name == '2.jpg' and not failed_once.is_set():
                failed_once.set()
                raise ConnectionResetError('connection temporarily lost')
            return real(target, source, expected, reserved=reserved)
        with patch.object(smb, 'publish_jpeg', temporary_outage), patch.object(self.app.nas, '_render', wraps=self.app.nas._render) as renders:
            self.app.queue.command('start')
            self.wait()
        self.assertTrue(failed_once.is_set())
        self.assertEqual(renders.call_count, 1)
        self.assertEqual(self.app.nas.status(ident)['writtenImageCount'], 6)
        self.assertEqual(list(self.request(ident).parent.glob('*.json')), [self.request(ident)])

    def test_update_checkpoint_drains_writes_and_restarts_queued_delivery(self):
        import nas_protocol as smb
        ident = self.enqueue()['exportId']
        initial = self.app.nas.status(ident)
        entered, release = threading.Event(), threading.Event()
        real = smb.publish_jpeg
        def gated(*args, **kwargs):
            entered.set()
            if not release.wait(8):
                raise TimeoutError('test gate')
            return real(*args, **kwargs)
        with patch.object(smb, 'publish_jpeg', gated):
            self.app.queue.command('start')
            try:
                self.assertTrue(entered.wait(6))
                self.until(lambda: (self.app.nas.root/ident/'items.json').is_file(), '本批本机成品尚未传给上传队列')
                self.app.command('prepare-update')
                self.assertFalse(self.request(ident).exists())
            finally:
                release.set()
            self.wait()
        info = self.app.nas.status(ident)
        self.assertEqual(info['status'], 'staged')
        self.assertGreaterEqual(info['writtenImageCount'], 1)
        self.assertLessEqual(info['writtenImageCount'], self.app.nas.image_writer_limit)
        self.assertFalse(self.request(ident).exists())
        self.app.nas.shutdown()
        other = Service(self.app.root, nas_root=self.share)
        self.addCleanup(other.nas.shutdown)
        self.until(lambda: not other.nas.uploading, '更新后未按原批次交付')
        final = json.loads(self.request(ident).read_bytes())
        self.assertEqual((final['sourceDirectory'],final['batchId']),(initial['sourceDirectory'],initial['batchId']))

    def test_directory_conflict_waits_for_sibling_writer_before_allocating_again(self):
        import nas_protocol as smb
        ident = self.enqueue()['exportId']
        initial = self.app.nas.status(ident)['sourceDirectory']
        original = self.share/'incoming/成品'/initial
        occupied = original/'001/01.jpg'
        occupied.parent.mkdir()
        occupied.write_bytes(b'keep foreign file')
        real = smb.publish_jpeg
        second, conflict, release = threading.Event(), threading.Event(), threading.Event()
        def ordered(target, *args, **kwargs):
            if target == occupied:
                if not second.wait(6):
                    raise TimeoutError('sibling did not start')
                try:
                    return real(target, *args, **kwargs)
                except smb.DestinationConflict:
                    conflict.set()
                    raise
            if target == original/'001/02.jpg':
                second.set()
                if not release.wait(8):
                    raise TimeoutError('test gate')
            return real(target, *args, **kwargs)
        with patch.object(smb, 'publish_jpeg', ordered):
            self.app.queue.command('start')
            try:
                self.assertTrue(conflict.wait(6))
                self.assertEqual(list(original.parent.iterdir()), [original])
                self.assertFalse(self.request(ident).exists())
            finally:
                release.set()
            self.wait()
        new = json.loads(self.request(ident).read_bytes())['sourceDirectory']
        self.assertEqual(new, initial + '-2')
        self.assertEqual(occupied.read_bytes(), b'keep foreign file')
        self.assertTrue((original/'001/02.jpg').exists())

    @staticmethod
    def utc():
        from datetime import datetime, timezone
        return datetime.now(timezone.utc).isoformat(timespec='milliseconds')

    def wait_clean(self, ident, expected, app=None):
        client = app or self.app
        self.until(lambda: client.nas.status(ident).get('cleanupStatus') == expected and ident not in client.nas.cleanup_threads,
                   '本地清理未到达 ' + expected + ' ' + str(client.nas._entry(ident)['nas']))
        return client.nas.status(ident)

    def next_verify(self, ident, processed=()):
        found = []
        def locate():
            for f in self.request(ident).parent.glob(ident+'.*.verify.json'):
                value = json.loads(f.read_bytes())
                if value['nonce'] not in processed:
                    found.append(value)
                    return True
            return False
        self.until(locate, '未收到新的复核请求')
        return found[0]

    def answer_verify(self, ident, req, **changes):
        seal = json.loads(self.request(ident).read_bytes())
        folder = self.share/'results/按请求/peter'/ident
        ready = json.loads((folder/'urls.json').read_bytes())
        good = all(hashlib.sha256((self.share/'incoming/成品'/seal['sourceDirectory']/item['file']).read_bytes()).hexdigest()==item['sha256']
                   for item in seal['items'])
        response = dict(req, status='verified' if good else 'mismatch', checkedCount=len(seal['items']),
                        workbookSha256=ready['workbook']['sha256'], verifiedAt=self.utc())
        response.update(changes)
        path = folder/('verify-'+req['nonce']+'.json')
        temp = path.with_suffix('.part')
        temp.write_text(json.dumps(response),encoding='utf-8')
        temp.replace(path)

    def test_streams_a_whole_set_before_the_last_product_finishes_for_direct_and_queue(self):
        import parallel_batch
        real = parallel_batch.prepare_product
        for queued in (False, True):
            release = threading.Event()
            def hold(renderer, path, *args):
                if Path(path).name == 'leaf.png' and not release.wait(7):
                    raise TimeoutError('second product gate')
                return real(renderer, path, *args)
            with patch.object(parallel_batch,'prepare_product',hold):
                if queued:
                    ident = self.enqueue()['exportId']
                    self.app.queue.command('start')
                else:
                    ident = self.start()
                try:
                    self.until(lambda: self.app.nas.status(ident).get('firstSetUploadedAt'), '整套未在下一套结束前写入')
                    info = self.app.nas.status(ident)
                    self.assertEqual(info['localImageCount'],3)
                    location = self.share/'incoming/成品'/info['sourceDirectory']
                    self.assertEqual(len(list((location/'001').glob('*.jpg'))),3)
                    self.assertFalse(self.request(ident).exists())
                finally:
                    release.set()
                self.wait()
            self.make_ready(ident,verified_at=self.utc())
            info = self.wait_clean(ident,'cleaned')
            self.assertEqual((info['cleanedCount'],info['cleanupProof']),(6,'fresh'))
            self.assertLess(info['firstSetUploadedAt'],info['lastSetCompletedAt'])
            self.assertLessEqual(info['lastImageWrittenAt'],info['excelReadyAt'])
            self.assertLessEqual(info['excelReadyAt'],info['cleanedAt'])
            self.assertFalse(list(self.request(ident).parent.glob(ident+'.*.verify.json')))
            local=self.app.nas.root/ident
            self.assertEqual(list((local/'images').iterdir()),[])
            for filename in ('plan.json','manifest.json','items.json','result.json','spool.sqlite3'):
                self.assertTrue((local/filename).is_file())
            self.assertEqual(len(list(location.rglob('*.jpg'))),6)
            self.assertTrue((self.source/'leaf.png').is_file())
            self.app.nas.retry(ident)
            self.assertEqual(list((local/'images').iterdir()),[])

    def test_incomplete_set_stays_off_nas_and_retry_only_renders_the_failed_sku(self):
        import copy
        import parallel_batch
        original = parallel_batch.prepare_product
        allow_failure = threading.Event()
        partial = threading.Event()
        def interrupt_leaf(renderer, source, *args):
            if Path(source).name != 'leaf.png':
                return original(renderer, source, *args)
            def first_scene_only(*render_args):
                with_stream = renderer.render(*render_args)
                try:
                    yield next(with_stream)
                    partial.set()
                    raise ValueError('第二个场景中断')
                finally:
                    with_stream.close()
            if not allow_failure.wait(7):
                raise TimeoutError()
            leaf = copy.copy(renderer)
            leaf.render = first_scene_only
            return original(leaf, source, *args)
        with patch.object(parallel_batch, 'prepare_product', interrupt_leaf):
            ident = self.start()
            try:
                self.until(lambda: self.app.nas.status(ident).get('firstSetUploadedAt'), '完整的第一套未写入')
            finally:
                allow_failure.set()
            self.wait()
        self.assertTrue(partial.is_set())
        info = self.app.nas.status(ident)
        folder = self.share / 'incoming/成品' / info['sourceDirectory']
        self.assertEqual(info['status'], 'render_incomplete')
        self.assertFalse(self.request(ident).exists())
        self.assertEqual(sorted(p.relative_to(folder).as_posix() for p in folder.rglob('*.jpg')),
                         ['001/01.jpg','001/02.jpg','001/03.jpg'])
        with patch.object(parallel_batch, 'prepare_product', wraps=original) as rendered:
            self.app.nas.retry(ident)
            self.wait()
        self.assertEqual([Path(c.args[1]).name for c in rendered.call_args_list], ['leaf.png'])
        seal = json.loads(self.request(ident).read_bytes())
        self.assertEqual((seal['exportId'], seal['sourceDirectory'], seal['batchId']),
                         (ident, info['sourceDirectory'], info['batchId']))
        self.assertEqual(len(seal['items']), 6)

    def test_fresh_window_expiring_during_cleanup_requires_a_nonce_for_remaining_files(self):
        import nas_spool
        from nas_pinned import Pinned
        first = threading.Event()
        original = Pinned.dispose
        def retire(handle):
            original(handle)
            first.set()
        def tick():
            return time.monotonic() + (121 if first.is_set() else 0)
        ident = self.start()
        self.wait()
        self.app.nas.verify_interval = .01
        with patch.object(nas_spool, 'monotonic', tick), patch.object(Pinned, 'dispose', retire):
            self.make_ready(ident, verified_at=self.utc())
            self.app.nas.status(ident)
            verify = self.next_verify(ident)
            self.assertTrue(first.is_set())
            self.assertEqual(len(list((self.app.nas.root/ident/'images').iterdir())), 5)
            self.answer_verify(ident, verify)
            self.assertEqual(self.wait_clean(ident, 'cleaned')['cleanupProof'], 'nonce')

    def test_verify_timeout_keeps_local_images_and_retries_with_a_new_nonce(self):
        ident = self.start()
        self.wait()
        self.app.nas.verify_interval = .01
        self.app.nas.verify_timeout = .15
        self.make_ready(ident)
        self.app.nas.status(ident)
        self.wait_clean(ident, 'blocked')
        expired = self.next_verify(ident)
        images = self.app.nas.root/ident/'images'
        self.assertEqual(len(list(images.iterdir())), 6)
        self.answer_verify(ident, expired)
        self.app.nas.verify_timeout = 4
        self.app.nas.retry_cleanup(ident)
        current = self.next_verify(ident, {expired['nonce']})
        self.answer_verify(ident, current)
        self.assertEqual(self.wait_clean(ident, 'cleaned')['cleanupNonce'], current['nonce'])
        self.assertFalse(list(images.iterdir()))

    def test_all_remaining_files_are_checked_before_the_first_local_deletion(self):
        import os
        for fault in ('edit','missing','replacement','hardlink'):
            ident = self.start()
            self.wait()
            images = self.app.nas.root/ident/'images'
            suspect=images/'6.jpg'
            keep = {p:p.read_bytes() for p in images.glob('*.jpg') if p!=suspect}
            contents=suspect.read_bytes()
            if fault=='edit':
                suspect.write_bytes(b'changed')
            elif fault=='missing':
                suspect.unlink()
            else:
                # Keep the original identity allocated, even on filesystems which recycle file IDs.
                suspect.rename(self.root/('original-'+ident+'.jpg'))
                if fault=='replacement': suspect.write_bytes(contents)
                else:
                    outside=self.root/('untouched-'+ident+'.jpg')
                    outside.write_bytes(contents)
                    os.link(outside,suspect)
            unrelated=images/'unrelated.jpg';unrelated.write_bytes(b'keep other files')
            self.make_ready(ident,verified_at=self.utc())
            info=self.wait_clean(ident,'blocked')
            self.assertTrue(info.get('cleanupMessage'))
            self.assertEqual({p:p.read_bytes() for p in keep},keep)
            self.assertEqual(unrelated.read_bytes(),b'keep other files')
            with patch('os.startfile',create=True) as opener:
                self.app.nas.open_workbook(ident)
                self.assertEqual(opener.call_count,1)

    def test_restart_requires_new_nonce_and_refuses_mismatched_verifications(self):
        ident=self.start()
        self.wait()
        local=self.app.nas.root/ident/'images'
        original={p.name:p.read_bytes() for p in local.glob('*.jpg')}
        self.app.nas.shutdown()
        self.make_ready(ident,verified_at=self.utc())
        other=Service(self.app.root,nas_root=self.share)
        self.addCleanup(other.nas.shutdown)
        other.nas.verify_interval=.01
        self.assertEqual(other.nas.status(ident)['status'],'ready')
        used=set()
        for bad in [dict(nonce='a'*32),dict(checkedCount=True),dict(workbookSha256='0'*64),
                    dict(verifiedAt='yesterday'),dict(status='not_ready'),dict(status='invalid_request'),dict(status='unknown')]:
            req=self.next_verify(ident,used);used.add(req['nonce'])
            self.assertRegex(req['nonce'],r'^[a-f0-9]{32}$')
            self.answer_verify(ident,req,**bad)
            self.wait_clean(ident,'blocked',other)
            self.assertEqual({p.name:p.read_bytes() for p in local.glob('*.jpg')},original)
            other.nas.retry_cleanup(ident)
        req=self.next_verify(ident,used)
        self.answer_verify(ident,req)
        self.assertEqual(self.wait_clean(ident,'cleaned',other)['cleanupProof'],'nonce')
        self.assertFalse(list(local.iterdir()))

    def test_partial_cleanup_recovers_only_owned_files_after_nas_reverification(self):
        from nas_pinned import Pinned
        ident=self.start()
        self.wait()
        local=self.app.nas.root/ident/'images'
        manifest=json.loads(self.request(ident).read_bytes())
        remote=self.share/'incoming/成品'/manifest['sourceDirectory']/manifest['items'][0]['file']
        original=remote.read_bytes()
        dispose=Pinned.dispose
        calls=[]
        def interrupted(handle):
            calls.append(handle.path.name)
            if len(calls)==2: raise OSError('cleanup interrupted after recorded rename')
            return dispose(handle)
        with patch.object(Pinned,'dispose',interrupted):
            self.make_ready(ident,verified_at=self.utc())
            self.wait_clean(ident,'blocked')
        self.assertEqual(len(calls),2)
        self.assertFalse((local/'1.jpg').exists())
        self.assertTrue(list(local.glob('.cleanup-*-2.jpg')))
        untouched=local/'1.jpg'
        untouched.write_bytes(b'new unrelated file at an already cleaned name')
        remaining={p.name:p.read_bytes() for p in local.iterdir()}
        remote.write_bytes(b'NAS item changed before resumed cleanup')
        self.app.nas.verify_interval=.01
        self.app.nas.retry_cleanup(ident)
        bad=self.next_verify(ident)
        self.answer_verify(ident,bad)
        self.wait_clean(ident,'blocked')
        self.assertEqual({p.name:p.read_bytes() for p in local.iterdir()},remaining)
        remote.write_bytes(original)
        self.app.nas.retry_cleanup(ident)
        good=self.next_verify(ident,{bad['nonce']})
        self.answer_verify(ident,good)
        info=self.wait_clean(ident,'cleaned')
        self.assertEqual(info['cleanedCount'],6)
        self.assertEqual(list(local.iterdir()),[untouched])
        self.assertEqual(untouched.read_bytes(),remaining['1.jpg'])

    def test_old_receipt_expiry_missing_timestamp_and_existing_request_need_nonces(self):
        for case in ('missing_timestamp','expired','prior_request'):
            ident=self.start()
            self.wait()
            if case=='expired':
                digest,tick=self.app.nas.fresh_requests[ident]
                self.app.nas.fresh_requests[ident]=(digest,tick-121)
            elif case=='prior_request':
                self.app.nas.retry(ident)
                self.wait()
            self.make_ready(ident,verified_at=None if case=='missing_timestamp' else self.utc())
            self.app.nas.verify_interval=.01
            self.app.nas.status(ident)
            req=self.next_verify(ident)
            self.assertTrue((self.app.nas.root/ident/'images/1.jpg').is_file())
            self.answer_verify(ident,req)
            self.assertEqual(self.wait_clean(ident,'cleaned')['cleanupProof'],'nonce')

    def test_unverified_excel_or_pre_upgrade_batch_keep_the_original_spool(self):
        ident=self.start()
        self.wait()
        raw=self.request(ident).read_bytes()
        response,folder=self.make_ready(ident)
        (folder/response['workbook']['file']).unlink()
        self.assertNotEqual(self.app.nas.status(ident)['status'],'ready')
        self.assertTrue((self.app.nas.root/ident/'images/1.jpg').exists())
        self.assertEqual(self.request(ident).read_bytes(),raw)
        old=self.enqueue()['exportId']
        self.app.queue.jobs[-1]['plan']['nas'].pop('spoolVersion')
        self.app.queue.command('start')
        self.wait()
        self.make_ready(old,verified_at=self.utc())
        info=self.app.nas.status(old)
        self.assertEqual(info['status'],'ready')
        self.assertNotIn('cleanupStatus',info)
        self.assertEqual(len(list((self.app.nas.root/old/'images').glob('*.jpg'))),6)

    def test_manifest_uses_current_naming_keeps_local_preferences_and_ignores_old_images(self):
        self.settings.update(naming=dict(folder='ITEM_{index:04}', image='{folder}_{scene:02}', start=12))
        prior = dict(self.app.preferences)
        ident = self.start(scene_selection={'a': ['3', '1']})
        self.wait()
        manifest = json.loads(self.request(ident).read_bytes())
        self.assertEqual(manifest['schemaVersion'], 2)
        self.assertRegex(manifest['sourceDirectory'], r'^Peter/\d{4}-\d{2}-\d{2} 帆布画$')
        self.assertEqual([item['sku'] for item in manifest['items']], ['ITEM_0012'] * 2 + ['ITEM_0013'] * 2)
        self.assertEqual([item['slot'] for item in manifest['items']], [1, 2, 1, 2])
        directory = self.share / 'incoming/成品' / manifest['sourceDirectory']
        for item in manifest['items']:
            content = (directory / item['file']).read_bytes()
            self.assertTrue(content.startswith(b'\xff\xd8') and content.endswith(b'\xff\xd9'))
            self.assertEqual(hashlib.sha256(content).hexdigest(), item['sha256'])
        self.assertEqual(self.app.preferences, prior)
        (directory / 'history.jpg').write_bytes(b'old')
        raw = self.request(ident).read_bytes()
        self.app.nas.retry(ident)
        self.wait()
        self.assertEqual(self.request(ident).read_bytes(), raw)
        self.assertEqual(len(manifest['items']), 4)

    def test_queue_dispatches_next_local_job_while_excel_is_pending(self):
        job = self.enqueue()
        ident = job['exportId']
        self.assertEqual(self.app.nas.status(ident)['status'], 'queued')
        self.enqueue(nas=None, output=str(self.output))
        self.app.queue.command('start')
        self.wait()
        nas, local = self.app.queue.summary()['jobs']
        self.assertEqual([nas['status'], local['status']], ['done', 'done'])
        self.assertEqual(nas['nas']['status'], 'awaiting_result')
        self.assertTrue(list(self.output.rglob('*.png')))
        self.assertNotIn('exportId', local)
        self.make_ready(ident)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            with self.app.lock:
                if self.app.queue.summary()['jobs'][0]['nas']['status'] == 'ready':
                    break
            time.sleep(.02)
        self.assertEqual(self.app.queue.summary()['jobs'][0]['nas']['status'], 'ready')

    def test_same_name_conflict_chooses_fresh_directory_but_preserves_sealed_request(self):
        job = self.enqueue()
        ident = job['exportId']
        nas = self.app.queue.jobs[0]['plan']['nas']
        original = self.share / 'incoming/成品' / nas['sourceDirectory'] / nas['rows'][0]['file']
        original.parent.mkdir(parents=True)
        original.write_bytes(b'older product')
        self.app.queue.command('start')
        self.wait()
        raw = self.request(ident).read_bytes()
        manifest = json.loads(raw)
        self.assertNotEqual(manifest['sourceDirectory'], nas['sourceDirectory'])
        self.assertEqual(original.read_bytes(), b'older product')
        target = self.share / 'incoming/成品' / manifest['sourceDirectory'] / manifest['items'][0]['file']
        target.unlink()
        self.app.nas.retry(ident)
        self.wait()
        self.assertEqual(hashlib.sha256(target.read_bytes()).hexdigest(), manifest['items'][0]['sha256'])
        self.assertEqual(self.request(ident).read_bytes(), raw)
        self.request(ident).write_bytes(b'already belongs to another request')
        self.app.nas.retry(ident)
        self.wait()
        self.assertEqual(self.app.nas.status(ident)['status'], 'request_conflict')
        self.assertEqual(self.request(ident).read_bytes(), b'already belongs to another request')

    def test_stop_before_request_publication_resumes_same_id_and_directory(self):
        import nas_protocol
        entered, release = threading.Event(), threading.Event()
        publish = nas_protocol.publish
        def gated(target, expected, write, checkpoint):
            if target.parent.parent.name == '导出请求':
                entered.set()
                if not release.wait(5):
                    raise TimeoutError()
            return publish(target, expected, write, checkpoint)
        with patch.object(nas_protocol, 'publish', gated):
            ident = self.start()
            self.assertTrue(entered.wait(5))
            self.app.command('stop')
            release.set()
            self.wait()
        self.assertFalse(self.request(ident).exists())
        info = self.app.nas.status(ident)
        self.assertEqual(info['status'], 'stopped')
        self.app.resume(self.app.history[0]['path'])
        self.wait()
        manifest = json.loads(self.request(ident).read_bytes())
        self.assertEqual(manifest['sourceDirectory'], info['sourceDirectory'])
        self.assertEqual(manifest['batchId'], info['batchId'])

    def test_error_receipts_are_actionable_and_never_open_a_workbook(self):
        ident = self.start()
        self.wait()
        raw = self.request(ident).read_bytes()
        manifest = json.loads(raw)
        minimal = dict(schemaVersion=2, operatorId='peter', exportId=ident, batchId=None,
                       manifestSha256=hashlib.sha256(raw).hexdigest(), items=[])
        for status in ('invalid_request', 'request_conflict'):
            self.result(ident, dict(minimal, status=status, error='test'))
            self.assertEqual(self.app.nas.status(ident)['status'], status)
        issue = dict(file=manifest['items'][0]['file'], sku='001', slot=1)
        for status, field in [('waiting_for_images', 'missing'), ('batch_mismatch', 'mismatched')]:
            self.result(ident, dict(manifest, **{field:[issue]}, status=status, manifestSha256=minimal['manifestSha256']))
            result = self.app.nas.status(ident)
            self.assertEqual((result['status'], result[field]), (status, [issue]))
            with self.assertRaises(ValueError):
                self.app.nas.open_workbook(ident)

    def test_offline_delivery_survives_and_uses_original_operator_spelling(self):
        offline = self.root / 'offline-share'
        self.app.nas.share = offline
        self.options['parentDirectory'] = 'peter/方形'
        ident = self.start()
        self.wait()
        self.assertEqual(self.app.nas.status(ident)['status'], 'transfer_failed')
        self.share.rename(offline)
        with patch.object(self.app, 'manifest', side_effect=AssertionError('重复套图')):
            self.app.nas.retry(ident)
            self.wait()
        raw = (offline / 'incoming/导出请求/peter' / (ident + '.json')).read_bytes()
        self.assertRegex(json.loads(raw)['sourceDirectory'], r'^Peter/\d{4}-\d{2}-\d{2} 帆布画$')

    def test_new_exports_use_distinct_ids_and_only_open_their_own_result(self):
        first = self.start()
        self.wait()
        second = self.start()
        self.wait()
        a = json.loads(self.request(first).read_bytes())
        b = json.loads(self.request(second).read_bytes())
        for key in ('exportId', 'batchId', 'sourceDirectory'):
            self.assertNotEqual(a[key], b[key])
        ready, _ = self.make_ready(first)
        self.result(second, ready)
        self.assertEqual(self.app.nas.status(second)['status'], 'verification_failed')
        self.assertEqual(self.app.nas.status(first)['status'], 'ready')

    def test_queue_freezes_admission_date_and_each_pair_across_restart_and_conflict(self):
        self.app.nas.poll_interval = 60
        first_settings = dict(self.settings, export_scope='selected', selected_artworks=[str(self.source / 'flower.png')])
        second_settings = dict(first_settings, selected_artworks=[str(self.source / 'leaf.png')])
        with patch('nas_export.admission_date', return_value='2026-11-24'):
            a = self.enqueue(ids=['a'], settings=first_settings)['exportId']
            b = self.enqueue(ids=['b'], settings=second_settings)['exportId']
        base = 'Peter/2026-11-24 帆布画'
        self.assertEqual([j['nas']['sourceDirectory'] for j in self.app.queue.summary()['jobs']], [base, base + '-2'])
        self.assertTrue(self.app.nas.status(b)['directoryReserved'])
        job = self.app.queue.jobs[1]
        image = self.share / 'incoming/成品' / (base + '-2') / job['plan']['nas']['rows'][0]['file']
        image.parent.mkdir(parents=True)
        image.write_bytes(b'pre-existing content')
        self.app.nas.shutdown()
        self.app = fixtures.ExportRuleTests.batch_service(self.root)
        self.app.nas.share = self.share
        self.app.nas.poll_interval = 60
        self.addCleanup(self.app.nas.shutdown)
        with patch('nas_export.admission_date', side_effect=AssertionError('跨夜执行或重试时重新读取了日期')):
            self.app.queue.command('start')
            self.wait()
            raw = self.request(b).read_bytes()
            self.app.nas.retry(b)
            self.wait()
            self.assertEqual(self.request(b).read_bytes(), raw)
        self.assertEqual(image.read_bytes(), b'pre-existing content')
        self.assertEqual([json.loads(self.request(k).read_bytes())['sourceDirectory'] for k in (a,b)], [base, base + '-3'])
        first, second = self.app.queue.summary()['jobs']
        self.assertEqual((first['templates'], first['samples']), (['Alpha'], ['flower.png']))
        self.assertEqual((second['templates'], second['samples']), (['Beta'], ['leaf.png']))
        self.assertEqual(Path(second['output']), self.share / 'incoming/成品' / (base + '-3'))

    def test_parallel_workstations_skip_existing_folders_and_preview_does_not_reserve(self):
        from concurrent.futures import ThreadPoolExecutor
        other = Service(self.root / 'other-data', nas_root=self.share)
        other.templates = self.app.templates
        self.addCleanup(other.nas.shutdown)
        base = 'Peter/2026-11-24 Alpha'
        existing = self.share / 'incoming/成品' / base
        existing.mkdir()
        nas = dict(operatorId='peter')
        def submit(app):
            return app.queue.add(dict(ids=['a'], settings=self.settings, input=str(self.source),
                                      request_id=str(uuid.uuid4()), nas=nas))['exportId']
        with patch('nas_export.admission_date', return_value='2026-11-24'):
            preview = self.app.prepare_batch(['a'], self.source, '', self.settings, nas=nas)['nas']
            for _ in range(2):
                self.assertEqual(self.app.nas.allocate(preview, reserve=False)['sourceDirectory'], base + '-2')
            self.assertEqual(list(existing.parent.iterdir()), [existing])
            with ThreadPoolExecutor(2) as pool:
                a, b = pool.map(submit, [self.app, other])
            actual = {self.app.nas.status(a)['sourceDirectory'], other.nas.status(b)['sourceDirectory']}
            self.assertEqual(actual, {base + '-2', base + '-3'})
            (self.share / 'incoming/成品/Lily').mkdir()
            lily = self.enqueue(nas=dict(operatorId='lily'))['exportId']
            self.assertEqual(self.app.nas.status(lily)['sourceDirectory'], 'Lily/2026-11-24 Alpha')

    def test_blank_product_uses_psd_filename_and_next_admission_day_starts_fresh(self):
        self.app.templates[0]['path'] = str(self.root / '帆布画.psd')
        with patch('nas_export.admission_date', return_value='2026-11-24'):
            first = self.enqueue(nas=dict(operatorId='peter', product='  '))['exportId']
        with patch('nas_export.admission_date', return_value='2026-11-25'):
            second = self.enqueue(nas=dict(operatorId='peter'))['exportId']
        self.assertEqual([self.app.nas.status(k)['product'] for k in (first, second)], ['帆布画'] * 2)
        self.assertEqual([self.app.nas.status(k)['sourceDirectory'] for k in (first, second)],
                         ['Peter/2026-11-24 帆布画', 'Peter/2026-11-25 帆布画'])

    def test_failed_queue_save_releases_only_the_new_empty_reservation(self):
        parent = self.share / 'incoming/成品/Peter'
        prior = parent / '2026-11-24 帆布画'
        prior.mkdir()
        (prior / 'existing.txt').write_bytes(b'prior')
        with patch('nas_export.admission_date', return_value='2026-11-24'):
            with patch.object(self.app.queue, '_commit', side_effect=OSError('模拟写盘失败')):
                with self.assertRaises(OSError):
                    self.enqueue()
            self.assertEqual(list(parent.iterdir()), [prior])
            self.assertFalse(self.app.queue.jobs)
            ident = self.enqueue()['exportId']
        self.assertEqual(self.app.nas.status(ident)['sourceDirectory'], 'Peter/2026-11-24 帆布画-2')
        self.assertEqual((prior / 'existing.txt').read_bytes(), b'prior')

    def test_concurrent_replays_of_one_queue_request_only_reserve_one_folder(self):
        from concurrent.futures import ThreadPoolExecutor
        body = dict(request_id=str(uuid.uuid4()), ids=['a'], input=str(self.source), settings=self.settings, nas=self.options)
        with patch('nas_export.admission_date', return_value='2026-11-24'), ThreadPoolExecutor(4) as pool:
            replies = list(pool.map(self.app.queue.add, [body]*4))
        self.assertEqual(len({r['exportId'] for r in replies}), 1)
        self.assertEqual([p.name for p in (self.share / 'incoming/成品/Peter').iterdir()], ['2026-11-24 帆布画'])

    def test_offline_queued_jobs_keep_their_day_and_claim_available_numbers_in_fifo_order(self):
        self.app.nas.share = self.root / 'reconnected'
        with patch('nas_export.admission_date', return_value='2026-11-24'):
            ids = [self.enqueue()['exportId'] for _ in range(2)]
        base = 'Peter/2026-11-24 帆布画'
        self.assertEqual([self.app.nas.status(k)['directoryReserved'] for k in ids], [False, False])
        self.assertEqual([self.app.nas.status(k)['sourceDirectory'] for k in ids], [base, base + '-2'])
        (self.share / 'incoming/成品' / base).mkdir()
        self.share.rename(self.app.nas.share)
        self.share = self.app.nas.share
        with patch('nas_export.admission_date', side_effect=AssertionError('离线恢复时更换日期')):
            self.app.queue.command('start')
            self.wait()
        self.assertEqual([json.loads(self.request(k).read_bytes())['sourceDirectory'] for k in ids], [base + '-2', base + '-3'])

    def test_only_verified_receipts_expose_frontend_links(self):
        ident = self.start()
        self.wait()
        self.assertNotIn('items', self.app.nas.status(ident, include_items=True))
        ready, _ = self.make_ready(ident)
        self.assertEqual(self.app.nas.status(ident, include_items=True)['items'], ready['items'])
        self.assertNotIn('items', self.app.nas.status(ident))
        self.assertNotIn('items', self.app.history[0]['nas'])
        self.result(ident, dict(ready, batchId='other-batch'))
        self.assertNotIn('items', self.app.nas.status(ident, include_items=True))

    def test_legacy_queued_job_keeps_its_original_folder_date_on_conflict(self):
        ident = self.enqueue()['exportId']
        stored = self.app.queue.jobs[0]['plan']['nas']
        for key in ('archiveDate','directoryNumber','directoryReserved','spoolVersion'):
            stored.pop(key)
        old = 'Peter/旧品/套图_20261124_221000_1234567890abcdef'
        stored['sourceDirectory'] = old
        conflict = self.share / 'incoming/成品' / old / stored['rows'][0]['file']
        conflict.parent.mkdir(parents=True)
        conflict.write_bytes(b'original data')
        with patch('nas_export.admission_date', side_effect=AssertionError('旧批次使用了新的日期')):
            self.app.queue.command('start')
            self.wait()
        self.assertEqual(json.loads(self.request(ident).read_bytes())['sourceDirectory'], old + '-2')

    def test_archive_folder_handles_display_names_with_unicode_and_separators(self):
        from nas_export import directory_stem, folder_name
        value = '雪🌷' * 45 + '/新:款.'
        name = folder_name(directory_stem(dict(archiveDate='2026-11-24', product=value)), 100)
        self.assertTrue(name.startswith('2026-11-24 雪🌷'))
        self.assertTrue(name.endswith('-100'))
        self.assertLessEqual(len(name.encode('utf-8')), 255)
        self.assertLessEqual(len(name.encode('utf-16-le')) // 2, 150)
        self.assertNotIn('/', name)

    def test_retry_keeps_sealed_bytes_and_rejects_an_incomplete_local_inventory(self):
        ident = self.start()
        self.wait()
        raw = self.request(ident).read_bytes()
        folder = self.app.nas.root / ident
        (folder / 'manifest.json').unlink()
        self.app.nas.retry(ident)
        self.wait()
        self.assertEqual((folder / 'manifest.json').read_bytes(), raw)
        inventory = folder / 'items.json'
        items = json.loads(inventory.read_bytes())
        inventory.write_text(json.dumps(items[:-1]), encoding='utf-8')
        self.app.nas.retry(ident)
        self.wait()
        self.assertEqual(self.app.nas.status(ident)['status'], 'transfer_failed')
        self.assertEqual(self.request(ident).read_bytes(), raw)

    def test_manual_refresh_after_poll_timeout_finds_same_workbook(self):
        self.app.nas.poll_interval = .02
        self.app.nas.poll_seconds = .05
        ident = self.start()
        self.wait()
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and not self.app.history[0]['nas'].get('pollTimedOut'):
            time.sleep(.02)
        self.assertTrue(self.app.nas.status(ident)['pollTimedOut'])
        self.make_ready(ident)
        self.assertEqual(self.app.nas.status(ident)['status'], 'ready')

    def test_nas_over_limit_is_one_export_with_complete_skus_and_one_workbook(self):
        from zipfile import ZipFile
        from xml.etree import ElementTree

        with patch('nas_protocol.MAX_ITEMS', 4), patch.object(self.app.nas, '_start_cleanup'):
            ident = self.start()
            self.wait()
            self.assertEqual(len(self.app.history), 1)
            self.assertEqual(self.app.nas.status(ident)['partCount'], 2)
            self.assertFalse(self.request(ident).exists())
            first, second = [f'{ident}-{index}' for index in (1, 2)]
            manifests = [json.loads(self.request(part).read_bytes()) for part in (first, second)]
            self.assertEqual([len(manifest['items']) for manifest in manifests], [3, 3])
            self.assertEqual(manifests[0]['sourceDirectory'], manifests[1]['sourceDirectory'])
            self.assertFalse({r['sku'] for r in manifests[0]['items']} & {r['sku'] for r in manifests[1]['items']})
            self.make_ready(first)
            pending = self.app.nas.status(ident)
            self.assertEqual((pending['status'], pending['readyParts']), ('awaiting_result', 1))
            self.assertNotIn('workbook', pending)
            self.make_ready(second, url_start=3)
            result = self.app.nas.status(ident, include_items=True)
            self.assertEqual((result['status'], result['readyParts'], len(result['items'])), ('ready', 2, 6))
            with ZipFile(result['workbook']) as workbook:
                sheet = ElementTree.fromstring(workbook.read('xl/worksheets/sheet1.xml'))
                rows = [' '.join(row.itertext()) for row in sheet.findall('.//{*}row')]
                self.assertEqual(len(rows), 3)
                self.assertTrue(rows[1].startswith('001 '))
                self.assertTrue(rows[2].startswith('002 '))
                for item in result['items']:
                    self.assertIn(item['url'], ' '.join(rows))
            with patch('nas_export.os.startfile', create=True) as opened:
                self.app.nas.open_workbook(ident)
                opened.assert_called_once_with(result['workbook'])
            target = self.root / 'combined.xlsx'
            copy = self.app.nas.save_workbook(ident, lambda name: target)
            self.assertEqual(Path(copy['path']).read_bytes(), Path(result['workbook']).read_bytes())

    def test_nas_split_at_real_count_or_byte_limits_preserves_skus(self):
        import nas_group
        import nas_protocol as smb

        identity = dict(operatorId='peter', product='test', sourceDirectory='Peter/example',
                        exportId='a'*32, batchId='b'*32)
        items = []
        for i in range(20001):
            sku, slot = f'{i//7+1:05}', i%7+1
            items.append(dict(file=f'{sku}/{slot:02}.jpg', sku=sku, slot=slot, sha256='c'*64))
        self.assertEqual(nas_group.partition(identity, items[:20000]), [20000])
        ends = nas_group.partition(identity, items)
        self.assertEqual(ends, [19999, 20001])
        raw = nas_group.seal_bytes(dict(identity, partEnds=ends), items)
        parts = [json.loads(part)['items'] for part in nas_group.requests(raw)]
        self.assertEqual(parts[0] + parts[1], items)
        self.assertNotEqual(parts[0][-1]['sku'], parts[1][0]['sku'])
        with patch.object(smb, 'MAX_REQUEST', 2000):
            ends = nas_group.partition(identity, items[:21])
            self.assertGreater(len(ends), 1)
            raw = nas_group.seal_bytes(dict(identity, partEnds=ends), items[:21])
            self.assertTrue(all(len(part) <= 2000 for part in nas_group.requests(raw)))

    def test_split_queue_replays_first_request_if_second_submission_fails(self):
        import nas_protocol as smb

        publish = smb.publish
        failed = False

        def fail_once(target, checksum, write, checkpoint):
            nonlocal failed
            if target.name.endswith('-2.json') and target.parent.name == 'peter' and not failed:
                failed = True
                raise OSError('simulated SMB error')
            return publish(target, checksum, write, checkpoint)

        with patch.object(smb, 'MAX_ITEMS', 4), patch.object(smb, 'publish', side_effect=fail_once):
            job = self.enqueue()
            ident = job['exportId']
            self.assertEqual(job['partCount'], 2)
            self.app.queue.command('start')
            self.wait()
            self.assertEqual(self.app.nas.status(ident)['status'], 'transfer_failed')
            first = self.request(f'{ident}-1')
            before = first.read_bytes()
            self.assertFalse(self.request(f'{ident}-2').exists())
            self.app.nas.retry(ident)
            self.wait()
            self.assertEqual(first.read_bytes(), before)
            self.assertTrue(self.request(f'{ident}-2').exists())
            self.assertEqual(self.app.nas.status(ident)['status'], 'awaiting_result')
            self.assertEqual(len(self.app.history), 1)

    def test_split_cleanup_waits_for_each_nas_verification(self):
        self.app.nas.verify_interval = .01
        with patch('nas_protocol.MAX_ITEMS', 4):
            ident = self.start()
            self.wait()
            first, second = (f'{ident}-{number}' for number in (1, 2))
            self.make_ready(first)
            self.make_ready(second, url_start=3)
            self.assertEqual(self.app.nas.status(ident)['status'], 'ready')
            first_check, second_check = (self.next_verify(part) for part in (first, second))
            images = self.app.nas.root / ident / 'images'
            self.answer_verify(first, first_check)
            self.assertEqual(len(list(images.glob('*.jpg'))), 6)
            self.answer_verify(second, second_check)
            self.assertEqual(self.wait_clean(ident, 'cleaned')['cleanedCount'], 6)
            self.assertFalse(list(images.glob('*.jpg')))

    def test_nas_limits_fail_before_request_and_do_not_restrict_local_png(self):
        with patch('nas_protocol.MAX_REQUEST', 100), self.assertRaisesRegex(ValueError, '清单上限'):
            self.start()
        with patch('nas_protocol.MAX_IMAGE', 10):
            ident = self.start()
            self.wait()
        self.assertFalse(self.request(ident).exists())
        self.assertIn('25 MiB', self.app.nas.status(ident)['message'])
        self.app.batch(['a'], self.source, self.output, self.settings, scene_selection={'a':['2']})
        self.wait()
        self.assertEqual(len(list(self.output.rglob('*.png'))), 2)

    def test_flat_ready_requires_exact_batch_items_urls_and_workbook_on_every_open(self):
        self.settings['output_layout'] = 'flat'
        ident = self.start()
        self.wait()
        ready, folder = self.make_ready(ident)
        self.assertEqual([item['file'] for item in ready['items']], [f'{i}.jpg' for i in range(1, 7)])
        self.assertEqual({item['sku'] for item in ready['items']}, {'001', '002'})
        self.assertEqual(self.app.nas.status(ident)['status'], 'ready')
        with patch('os.startfile', create=True) as opened:
            self.app.nas.open_workbook(ident)
            self.assertEqual(Path(opened.call_args.args[0]).name, f'urls-{ident}.xlsx')
            (folder / ready['workbook']['file']).write_bytes(b'wrong workbook')
            with self.assertRaises(ValueError): self.app.nas.open_workbook(ident)
            self.assertEqual(opened.call_count, 1)
        for change in ({'batchId': 'old'}, {'items': ready['items'][:-1]},
                       {'items': [dict(ready['items'][0], url='https://other.invalid/old.jpg'), *ready['items'][1:]]},
                       {'workbook': dict(ready['workbook'], file='../other.xlsx')}):
            self.result(ident, dict(ready, **change))
            self.assertEqual(self.app.nas.status(ident)['status'], 'verification_failed')

    def test_preflight_rejects_wrong_scope_missing_main_and_duplicate_product_slots(self):
        with self.assertRaisesRegex(ValueError, '主图'):
            self.start(scene_selection={'a': ['2']})
        for parent in ('../Peter', 'Other/晚批', 'Peter/../Other'):
            with self.subTest(parent=parent), self.assertRaises(ValueError):
                self.app.batch(['a'], self.source, '', self.settings, nas=dict(self.options, parentDirectory=parent))
        settings = dict(self.settings, naming=dict(self.settings['naming'], folder='{name}'))
        with self.assertRaisesRegex(ValueError, '图位'):
            self.app.batch(['a', 'b'], self.source, '', settings, nas=self.options)
        self.assertFalse(list((self.share / 'incoming/导出请求').rglob('*.json')))

    def test_multiple_nas_templates_continue_sku_numbering_across_the_export(self):
        for layout in ('folders', 'flat'):
            with self.subTest(layout=layout):
                settings = dict(self.settings, output_layout=layout,
                                naming=dict(self.settings['naming'], start=8, image='{folder}_{scene:02}'))
                reply = self.app.batch(['a', 'b'], self.source, '', settings, nas=self.options,
                                       scene_selection={'a': ['1', '3'], 'b': ['1']})
                self.wait()
                items = json.loads(self.request(reply['exportId']).read_bytes())['items']
                self.assertEqual([(item['sku'], item['slot']) for item in items],
                                 [('008', 1), ('008', 2), ('009', 1), ('009', 2), ('010', 1), ('011', 1)])
                self.assertEqual(len({item['file'].casefold() for item in items}), 6)
                if layout == 'folders':
                    self.assertEqual(items[-1]['file'], '011/011_01.jpg')

    def test_save_excel_suggests_batch_name_and_copies_verified_bytes_without_opening(self):
        import re
        ident = self.start()
        self.wait()
        _, receipt_folder = self.make_ready(ident)
        target = self.root / 'saved.xlsx'
        with patch.object(self.app.nas, '_start_cleanup'), patch('nas_export.os.startfile', create=True) as opened:
            chooser = lambda name: target if re.fullmatch(r'[\d-]+_[\d-]+ 帆布画 2套\.xlsx', name) else self.fail(name)
            reply = self.app.nas.save_workbook(ident, chooser)
            self.assertEqual(Path(reply['path']), target)
            self.assertEqual(target.read_bytes(), (receipt_folder/f'urls-{ident}.xlsx').read_bytes())
            self.assertTrue(self.app.nas.save_workbook(ident, lambda name: None)['cancelled'])
            original = receipt_folder/f'urls-{ident}.xlsx'
            def replace_during_dialog(name):
                original.write_bytes(b'changed during save dialog')
                return target
            with self.assertRaisesRegex(ValueError, '导出期间发生变化'):
                self.app.nas.save_workbook(ident, replace_during_dialog)
            self.assertEqual(target.read_bytes(), b'workbook bytes from the NAS')
            self.assertFalse(list(self.root.glob('*.part')))
            opened.assert_not_called()

    def test_failed_render_does_not_submit_and_restart_retries_delivery_without_rendering(self):
        import parallel_batch
        with patch.object(parallel_batch, 'prepare_product', side_effect=ValueError('单项失败')):
            ident = self.start()
            self.wait()
        self.assertFalse(self.request(ident).exists())
        self.assertEqual(self.app.nas.status(ident)['status'], 'render_incomplete')
        self.app.nas.retry(ident)
        self.wait()
        raw = self.request(ident).read_bytes()
        self.request(ident).unlink()
        other = Service(self.app.root, nas_root=self.share)
        self.addCleanup(other.nas.shutdown)
        with patch.object(other, 'manifest', side_effect=AssertionError('重试交付不应重新套图')):
            other.nas.retry(ident)
            deadline = time.monotonic() + 10
            while other.control and time.monotonic() < deadline: time.sleep(.01)
        self.assertEqual(self.request(ident).read_bytes(), raw)

import json
import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from xml.etree import ElementTree
from zipfile import ZipFile

from cloud_export import (
    DEFAULT_IMAGE_ORIGINS,
    CloudExports,
    _is_valid_cloud_url,
    _parse_image_origins,
    _validate_receipt_data,
    assemble,
    checkpoint_links,
)
import test_export_rules as fixtures


class CloudLocalTests(unittest.TestCase):
    def test_expired_upload_telemetry_is_distinct_from_zero_speed(self):
        from service import Service

        with tempfile.TemporaryDirectory() as tmp:
            app = Service(Path(tmp))
            cloud = app.cloud
            cloud.active = 'active'
            cloud.jobs['active'] = dict(exportId='active', upload='running', confirmed=14)
            cloud.live_telemetry = ('active', time.monotonic(), {'bytesPerSecond': 0})
            live = app.progress_state()['cloudJobs'][0]
            self.assertEqual(live['telemetry']['bytesPerSecond'], 0)
            self.assertNotIn('telemetryStale', live)

            cloud.live_telemetry = ('active', time.monotonic() - 4, {'bytesPerSecond': 0})
            stale = app.progress_state()['cloudJobs'][0]
            self.assertNotIn('telemetry', stale)
            self.assertTrue(stale['telemetryStale'])
            self.assertEqual(stale['confirmed'], 14)

    def test_restart_queues_sealed_work_but_respects_explicit_pause(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _, source, output, settings = fixtures.make_batch(root)
            app = fixtures.ExportRuleTests.batch_service(root)
            with patch.object(app.cloud, 'session', side_effect=ValueError('QA stops before networking')):
                jobs = []
                for last_state in ('running', 'waiting', 'paused'):
                    ident = app.batch(['a'], source, output, settings, cloud={})['cloudId']
                    deadline = time.monotonic() + 8
                    while app.control is not None or app.cloud.active is not None:
                        self.assertLess(time.monotonic(), deadline)
                        time.sleep(.02)
                    app.cloud.update(ident, upload=last_state)
                    jobs.append(ident)
            restored = CloudExports(app)
            self.assertEqual(restored.upload_queue(), dict(activeId=None, waitingIds=jobs[:2]))
            self.assertEqual(restored.jobs[jobs[2]]['upload'], 'paused')

    def test_finished_batches_show_actual_queue_and_can_move_to_next_upload(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _, source, output, settings = fixtures.make_batch(root)
            app = fixtures.ExportRuleTests.batch_service(root)
            entered, release = threading.Event(), threading.Event()
            dispatched = []

            def session(_operator):
                dispatched.append(app.cloud.active)
                entered.set()
                release.wait(10)
                raise ValueError('QA stops before network upload')

            def render():
                ident = app.batch(['a'], source, output, settings, cloud={})['cloudId']
                deadline = time.monotonic() + 8
                while app.control is not None:
                    self.assertLess(time.monotonic(), deadline)
                    time.sleep(.02)
                return ident

            with patch.object(app.cloud, 'session', side_effect=session):
                try:
                    first = render()
                    self.assertTrue(entered.wait(3))
                    second, third = render(), render()
                    app.templates = []
                    self.assertEqual(app.state()['cloudUploadQueue'], dict(activeId=first, waitingIds=[second, third]))
                    self.assertEqual((app.cloud.jobs[third]['generated'], app.cloud.jobs[third]['confirmed']), (9, 0))
                    app.cloud.command(third, 'prioritize')
                    self.assertEqual(app.state()['cloudUploadQueue'], dict(activeId=first, waitingIds=[third, second]))
                    app.cloud.schedule(third)
                    self.assertEqual(app.state()['cloudUploadQueue']['waitingIds'], [third, second])
                    self.assertEqual(dispatched, [first])
                finally:
                    release.set()
                    deadline = time.monotonic() + 5
                    while app.cloud.active is not None:
                        self.assertLess(time.monotonic(), deadline)
                        time.sleep(.02)
            self.assertEqual(dispatched, [first, third, second])

    def test_pause_cancels_pending_automatic_retry(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _, source, output, settings = fixtures.make_batch(root)
            app = fixtures.ExportRuleTests.batch_service(root)
            with patch.object(app.cloud, 'retry_delays', (10,)), patch.object(
                    app.cloud, 'session', side_effect=ConnectionError('QA offline')) as session:
                ident = app.batch(['a'], source, output, settings, cloud={})['cloudId']
                deadline = time.monotonic() + 10
                while ident not in app.cloud.retry_timers:
                    self.assertLess(time.monotonic(), deadline)
                    time.sleep(.02)
                timer = app.cloud.retry_timers[ident]
                app.cloud.command(ident, 'pause')
                timer.join(2)
                self.assertFalse(timer.is_alive())
                self.assertEqual(session.call_count, 1)
                self.assertEqual(app.cloud.jobs[ident]['upload'], 'paused')
                self.assertNotIn(ident, app.cloud.retry_timers)
                while app.control is not None or app.cloud.active is not None:
                    self.assertLess(time.monotonic(), deadline)
                    time.sleep(.02)
            self.assertEqual(len(list(output.rglob('*.jpg'))), 9)

    def test_temporary_session_failure_requeues_original_batch(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _, source, output, settings = fixtures.make_batch(root)
            app = fixtures.ExportRuleTests.batch_service(root)
            with patch.object(app.cloud, 'retry_delays', (.02,), create=True), patch.object(
                    app.cloud, 'session', side_effect=[ConnectionError('QA offline'), ValueError('QA permanent')]) as session:
                ident = app.batch(['a'], source, output, settings, cloud={})['cloudId']
                deadline = time.monotonic() + 10
                while app.control is not None or app.cloud.jobs[ident]['upload'] not in ('failed', 'ready'):
                    self.assertLess(time.monotonic(), deadline)
                    time.sleep(.02)
            self.assertEqual(session.call_count, 2)
            self.assertEqual(app.cloud.jobs[ident]['message'], 'QA permanent')
            self.assertEqual(len(list(output.rglob('*.jpg'))), 9)

    def test_offline_upload_finishes_local_render_and_restart_retries_only_transfer(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _, source, output, settings = fixtures.make_batch(root)
            app = fixtures.ExportRuleTests.batch_service(root)
            with patch.object(app.cloud, 'retry_delays', (), create=True), patch.object(
                    app.cloud, '_call', side_effect=ConnectionError('QA offline')):
                ident = app.batch(['a'], source, output, settings, cloud={})['cloudId']
                stop = time.monotonic() + 12
                while app.control is not None or app.cloud.active is not None:
                    self.assertLess(time.monotonic(), stop)
                    time.sleep(.02)
            job = app.cloud.jobs[ident]
            self.assertEqual((job['render'], job['upload'], job['generated']), ('complete', 'failed', 9))
            self.assertEqual(job['groupImageCounts'], [9])
            self.assertEqual(job['groupGenerated'], [9])
            self.assertEqual(job['groupConfirmed'], [dict(confirmed=0, completeSets=0, partialSets=0)])
            self.assertEqual(len(list(output.rglob('*.jpg'))), 9)
            self.assertFalse(Path(job['workbookPath']).exists())
            private = app.cloud.root / ident
            self.assertFalse((private / 'images').exists())
            seal = (private / 'items.json').read_bytes()
            self.assertEqual(len(json.loads(seal)), 9)

            restored = CloudExports(app)
            with patch.object(app, 'start', side_effect=AssertionError('unexpected render')), patch.object(restored, 'schedule') as transfer:
                restored.command(ident, 'retry')
            transfer.assert_called_once_with(ident)
            self.assertEqual((private / 'items.json').read_bytes(), seal)
            self.assertEqual(restored.jobs[ident]['workbookPath'], job['workbookPath'])

            rows = [dict(number=number, file=item['file'], sha256=item['sha256'],
                         fileId=f'qa-{number}', url=f'{restored.api}/img/qa-{number}')
                    for number, item in enumerate(json.loads(seal), 1)]
            (private / 'urls.json').write_text(json.dumps(dict(exportId=ident, rows=rows)), encoding='utf-8')
            with patch.object(restored, 'session', side_effect=AssertionError('unexpected cloud session')) as session:
                with patch('cloud_export.assemble', side_effect=PermissionError('QA Excel locked')):
                    restored._transfer(ident)
                self.assertEqual(restored.jobs[ident]['upload'], 'failed')
                self.assertEqual(restored.jobs[ident]['deliveryStage'], 'excel')
                restored.command(ident, 'retry')
                deadline = time.monotonic() + 5
                while restored.active is not None:
                    self.assertLess(time.monotonic(), deadline)
                    time.sleep(.02)
            session.assert_not_called()
            self.assertEqual(restored.jobs[ident]['upload'], 'ready')
            self.assertEqual(restored.jobs[ident]['groupConfirmed'], [dict(confirmed=9, completeSets=3, partialSets=0)])
            self.assertTrue(Path(job['workbookPath']).is_file())


class CloudDualTrackUrlTests(unittest.TestCase):
    API = 'https://yuntu-workbench.gy1207981728.workers.dev'
    IMG = 'https://img.htcerp.app'

    @staticmethod
    def _write_checkpoint(folder, batch, records):
        with sqlite3.connect(folder / 'cloud.sqlite3') as db:
            db.execute('CREATE TABLE checkpoint(owner TEXT, meta TEXT)')
            db.execute('CREATE TABLE checkpoint_item(owner TEXT, itemId TEXT, data TEXT)')
            owner = batch['owner']
            meta = dict(ownerId=owner, clientTaskId=batch['batchId'], groupId=batch['groupId'])
            db.execute('INSERT INTO checkpoint VALUES (?,?)', (owner, json.dumps(meta)))
            for item_id, payload in records:
                db.execute('INSERT INTO checkpoint_item VALUES (?,?,?)', (owner, item_id, json.dumps(payload)))
        db.close()

    def test_server_config_loads_image_origins_and_validates_entries(self):
        from service import Service

        with tempfile.TemporaryDirectory() as tmp:
            app = Service(Path(tmp))
            self.assertEqual(app.cloud.image_origins, ('https://img.htcerp.app',))
        self.assertEqual(_parse_image_origins({}), DEFAULT_IMAGE_ORIGINS)
        self.assertEqual(_parse_image_origins({'imageBases': []}), ())
        self.assertEqual(
            _parse_image_origins({'imageBases': ['https://img.htcerp.app/', 'https://cdn.htcerp.app', 'https://img.htcerp.app']}),
            ('https://img.htcerp.app', 'https://cdn.htcerp.app'),
        )
        self.assertEqual(
            _parse_image_origins({'publicImageBases': ['https://public.htcerp.app/']}),
            ('https://public.htcerp.app',),
        )
        for bad in (
            {'imageBases': 'https://img.htcerp.app'},
            {'imageBases': ['http://img.htcerp.app']},
            {'imageBases': ['https://img.htcerp.app/prefix']},
            {'imageBases': ['https://img.htcerp.app?x=1']},
            {'imageBases': ['https://user@img.htcerp.app']},
        ):
            with self.assertRaises(ValueError):
                _parse_image_origins(bad)

    def test_is_valid_cloud_url_dual_track_and_strict_rejections(self):
        fid = 'abc_123-XYZ'
        self.assertTrue(_is_valid_cloud_url(f'{self.API}/img/{fid}', fid, self.API, (self.IMG,), '001/01.jpg'))
        self.assertTrue(_is_valid_cloud_url(f'{self.IMG}/{fid}.jpg', fid, self.API, (self.IMG,), '001/01.jpg'))
        self.assertTrue(_is_valid_cloud_url(f'{self.IMG}/{fid}.jpg', fid, self.API, (self.IMG,), ''))
        self.assertTrue(_is_valid_cloud_url(f'{self.IMG}/{fid}.png', fid, self.API, (self.IMG,), '001/01.PNG'))
        self.assertTrue(_is_valid_cloud_url(f'{self.IMG}/{fid}.webp', fid, self.API, (self.IMG,), '001/01.webp'))
        self.assertTrue(_is_valid_cloud_url(f'https://custom.img.test/{fid}.jpg', fid, self.API, ('https://custom.img.test/',), '001/01.jpg'))

        invalid_cases = [
            (f'https://evil.example/{fid}.jpg', fid, '001/01.jpg'),
            (f'https://img.htcerp.app.evil.com/{fid}.jpg', fid, '001/01.jpg'),
            (f'http://img.htcerp.app/{fid}.jpg', fid, '001/01.jpg'),
            (f'{self.IMG}/other_fid.jpg', fid, '001/01.jpg'),
            (f'{self.API}/img/other_fid', fid, '001/01.jpg'),
            (f'{self.IMG}/{fid}.png', fid, '001/01.jpg'),
            (f'{self.IMG}/{fid}.gif', fid, '001/01.jpg'),
            (f'{self.IMG}/{fid}.svg', fid, '001/01.jpg'),
            (f'{self.IMG}/{fid}.html', fid, '001/01.jpg'),
            (f'{self.IMG}/{fid}.JPG', fid, '001/01.jpg'),
            (f'{self.IMG}/{fid}', fid, '001/01.jpg'),
            (f'{self.IMG}/{fid}.jpg?v=1', fid, '001/01.jpg'),
            (f'{self.IMG}/{fid}.jpg#frag', fid, '001/01.jpg'),
            (f'{self.IMG}/img/{fid}.jpg', fid, '001/01.jpg'),
            (f'{self.IMG}/../{fid}.jpg', fid, '001/01.jpg'),
            (f'{self.API}/img/{fid}?v=1', fid, '001/01.jpg'),
            (f'{self.IMG}/../escape.jpg', '../escape', '001/01.jpg'),
            (f'{self.IMG}/a/b.jpg', 'a/b', '001/01.jpg'),
            (f'{self.IMG}/.jpg', '', '001/01.jpg'),
            (f'{self.IMG}/{fid}.txt', fid, '001/01.txt'),
        ]
        for url, test_fid, filename in invalid_cases:
            self.assertFalse(
                _is_valid_cloud_url(url, test_fid, self.API, (self.IMG,), filename),
                msg=f'Expected rejection for url={url!r} fid={test_fid!r} filename={filename!r}',
            )
        self.assertFalse(_is_valid_cloud_url(f'{self.IMG}/{fid}.jpg', fid, self.API, (), '001/01.jpg'))

    def test_validate_receipt_and_checkpoint_links_support_legacy_new_mixed_and_reject_bad(self):
        sha1 = '1' * 64
        sha2 = '2' * 64
        sha3 = '3' * 64
        items = [
            dict(file='sku1/01.jpg', sku='sku1', slot=1, sha256=sha1),
            dict(file='sku1/02.jpg', sku='sku1', slot=2, sha256=sha2),
            dict(file='sku1/03.jpg', sku='sku1', slot=3, sha256=sha3),
        ]
        batch = dict(
            exportId='a' * 32,
            batchId='batch-dual-track',
            owner='mockup-psd',
            groupId='mockup-carousel',
            rows=items,
        )

        # 1) Legacy track
        legacy_rows = [
            dict(number=i, file=item['file'], sha256=item['sha256'], fileId=f'leg-{i}', url=f'{self.API}/img/leg-{i}')
            for i, item in enumerate(items, 1)
        ]
        self.assertEqual(
            _validate_receipt_data(items, dict(exportId=batch['exportId'], rows=legacy_rows), batch, self.API),
            {1: f'{self.API}/img/leg-1', 2: f'{self.API}/img/leg-2', 3: f'{self.API}/img/leg-3'},
        )

        # 2) New direct track
        new_rows = [
            dict(number=i, file=item['file'], sha256=item['sha256'], fileId=f'new-{i}', url=f'{self.IMG}/new-{i}.jpg')
            for i, item in enumerate(items, 1)
        ]
        self.assertEqual(
            _validate_receipt_data(items, dict(exportId=batch['exportId'], rows=new_rows), batch, self.API),
            {1: f'{self.IMG}/new-1.jpg', 2: f'{self.IMG}/new-2.jpg', 3: f'{self.IMG}/new-3.jpg'},
        )

        # 3) Mixed legacy + new direct track in one batch
        mixed_rows = [legacy_rows[0], new_rows[1], new_rows[2]]
        self.assertEqual(
            _validate_receipt_data(items, dict(exportId=batch['exportId'], rows=mixed_rows), batch, self.API),
            {1: f'{self.API}/img/leg-1', 2: f'{self.IMG}/new-2.jpg', 3: f'{self.IMG}/new-3.jpg'},
        )

        # 4) Rejections in _validate_receipt_data
        bad_variants = [
            dict(number=1, file=items[0]['file'], sha256=sha1, fileId='bad-1', url='https://evil.example/bad-1.jpg'),
            dict(number=1, file=items[0]['file'], sha256=sha1, fileId='bad-1', url=f'{self.IMG}/mismatch.jpg'),
            dict(number=1, file=items[0]['file'], sha256=sha1, fileId='bad-1', url=f'{self.IMG}/bad-1.png'),
            dict(number=1, file=items[0]['file'], sha256=sha1, fileId='bad-1', url=f'{self.IMG}/bad-1.jpg?x=1'),
            dict(number=1, file=items[0]['file'], sha256=sha1, fileId='bad-1', url=f'{self.IMG}/../bad-1.jpg'),
            dict(number=1, file=items[0]['file'], sha256=sha1, fileId='../bad', url=f'{self.IMG}/../bad.jpg'),
        ]
        for bad_row in bad_variants:
            bad_receipt = dict(exportId=batch['exportId'], rows=[bad_row, new_rows[1], new_rows[2]])
            with self.assertRaises(ValueError):
                _validate_receipt_data(items, bad_receipt, batch, self.API)

        # 5) checkpoint_links accepts legacy + new direct and ignores bad URLs
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            self._write_checkpoint(folder, batch, [
                ('1', dict(id='1', status='success', relativePath=items[0]['file'], sha256=sha1, fileId='leg-1', url=f'{self.API}/img/leg-1')),
                ('2', dict(id='2', status='success', relativePath=items[1]['file'], sha256=sha2, fileId='new-2', url=f'{self.IMG}/new-2.jpg')),
                ('3', dict(id='3', status='success', relativePath=items[2]['file'], sha256=sha3, fileId='bad-3', url='https://evil.example/bad-3.jpg')),
            ])
            found = checkpoint_links(folder, batch, self.API)
            self.assertEqual(found, {1: (sha1, f'{self.API}/img/leg-1'), 2: (sha2, f'{self.IMG}/new-2.jpg')})

            for bad_fid, bad_url in (
                ('mismatch', f'{self.IMG}/other.jpg'),
                ('bad-ext', f'{self.IMG}/bad-ext.gif'),
                ('../trav', f'{self.IMG}/../trav.jpg'),
                ('bad-q', f'{self.IMG}/bad-q.jpg?token=1'),
            ):
                folder_bad = Path(tmp) / f'case-{abs(hash(bad_url))}'
                folder_bad.mkdir()
                self._write_checkpoint(folder_bad, batch, [
                    ('1', dict(id='1', status='success', relativePath=items[0]['file'], sha256=sha1, fileId=bad_fid, url=bad_url)),
                ])
                self.assertEqual(checkpoint_links(folder_bad, batch, self.API), {})

    def test_assemble_writes_new_direct_and_mixed_urls_to_workbook(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _, source, output, settings = fixtures.make_batch(root)
            app = fixtures.ExportRuleTests.batch_service(root)
            with patch.object(app.cloud, 'retry_delays', (), create=True), patch.object(
                    app.cloud, '_call', side_effect=ConnectionError('QA offline')):
                ident = app.batch(['a'], source, output, settings, cloud={})['cloudId']
                stop = time.monotonic() + 12
                while app.control is not None or app.cloud.active is not None:
                    self.assertLess(time.monotonic(), stop)
                    time.sleep(.02)
            private = app.cloud.root / ident
            items = json.loads((private / 'items.json').read_bytes())
            batch = json.loads((private / 'plan.json').read_bytes())['cloud']
            rows = [
                dict(
                    number=number,
                    file=item['file'],
                    sha256=item['sha256'],
                    fileId=f'mix-{number}',
                    url=(f'{self.IMG}/mix-{number}.jpg' if number % 2 else f'{app.cloud.api}/img/mix-{number}'),
                )
                for number, item in enumerate(items, 1)
            ]
            (private / 'urls.json').write_text(json.dumps(dict(exportId=ident, rows=rows)), encoding='utf-8')
            workbook = Path(app.cloud.jobs[ident]['workbookPath'])
            assemble(private, batch, app.cloud.api, workbook, image_origins=app.cloud.image_origins)
            self.assertTrue(workbook.is_file())
            with ZipFile(workbook) as book:
                sheet = book.read('xl/worksheets/sheet1.xml').decode('utf-8')
            values = {''.join(c.itertext()) for c in ElementTree.fromstring(sheet).findall('.//{*}c')}
            for row in rows:
                self.assertIn(row['url'], values)

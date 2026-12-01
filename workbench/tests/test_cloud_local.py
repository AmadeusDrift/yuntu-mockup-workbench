import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from cloud_export import CloudExports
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

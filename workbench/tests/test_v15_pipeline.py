"""Self-verifying tests for v1.5.0 pipeline resilience and backend robustness."""
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import uuid
import warnings
from pathlib import Path
from unittest.mock import patch
from urllib import error as urlerror

import numpy as np

import batch_delete
import cloud_export
import engine
import server as workbench_server
import test_export_rules as fixtures
from cloud_export import (
    EXCEL_LOCKED_MESSAGE,
    AuthExpiredUploadError,
    CloudExports,
    RetryableUploadError,
)
from core import quilt_warp


class FakeProcess:
    """Controllable Popen-like process stub for testing _read_upload and _terminate_process."""

    def __init__(self, lines, returncode=0, *, pid=99999, hang_terminate=False, hang_exit=False):
        self.stdout = io.StringIO(''.join(lines))
        self.stdin = io.StringIO()
        self.pid = pid
        self._returncode = returncode
        self.returncode = None
        self.hang_terminate = hang_terminate
        self.hang_exit = hang_exit
        self.terminated = False
        self.killed = False
        self._exited = False

    def poll(self):
        return self.returncode if self._exited else None

    def terminate(self):
        self.terminated = True
        if not self.hang_terminate:
            self._exited = True
            self.returncode = -15 if self.returncode is None else self.returncode

    def kill(self):
        self.killed = True
        self._exited = True
        self.returncode = -9

    def wait(self, timeout=None):
        if self.hang_exit and not self.killed:
            raise subprocess.TimeoutExpired(cmd='node', timeout=timeout or 0)
        if self.hang_terminate and self.terminated and not self.killed:
            raise subprocess.TimeoutExpired(cmd='node', timeout=timeout or 0)
        self._exited = True
        if self.returncode is None:
            self.returncode = self._returncode
        return self.returncode


def _write_valid_receipt(cloud, ident):
    folder = cloud.root / ident
    items = json.loads((folder / 'items.json').read_text(encoding='utf-8'))
    rows = [
        dict(number=idx, file=item['file'], sha256=item['sha256'],
             fileId=f'f_{idx}', url=f'{cloud.api}/img/f_{idx}')
        for idx, item in enumerate(items, 1)
    ]
    (folder / 'urls.json').write_text(
        json.dumps(dict(exportId=ident, rows=rows), ensure_ascii=False),
        encoding='utf-8',
    )
    return rows


class V15PipelineTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        _, self.source, self.output, self.settings = fixtures.make_batch(self.root)
        self.app = fixtures.ExportRuleTests.batch_service(self.root)

    def _wait_idle(self, timeout=12.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with self.app.lock:
                if self.app.control is None and self.app.cloud.active is None:
                    return
            time.sleep(0.02)
        self.fail('Timed out waiting for service/cloud to become idle')

    def _render_local_cloud_batch(self):
        with patch.object(self.app.cloud, 'schedule'), patch.object(
                self.app.cloud, '_call', side_effect=AssertionError('unexpected network')):
            ident = self.app.batch(['a'], self.source, self.output, self.settings, cloud={'product': 'v15'})['cloudId']
            self._wait_idle()
        return ident

    def _render_non_local_cloud_batch(self, product='cloud-only'):
        fake_session = {
            'token': 'tok-initial',
            'user': {'id': 'user-op1'},
            'groups': [{'id': 'grp-1', 'name': '业务组', 'status': 'active', 'permissions': {'upload': True}}],
        }
        with patch.object(self.app.cloud, 'require_service'), \
                patch.object(self.app.cloud, 'session', return_value=fake_session), \
                patch.object(self.app.cloud, 'schedule'):
            ident = self.app.batch(
                ['a'], self.source, '', self.settings,
                cloud={'operatorId': 'op1', 'groupId': 'grp-1', 'product': product},
            )['cloudId']
            self._wait_idle()
        return ident

    # --- 1. 断网阶梯重试 + 进度恢复清零计数 + 放宽网络错误识别 ---

    def test_retry_delays_ladder_and_exposed_retry_fields(self):
        self.assertEqual(CloudExports.retry_delays, (2, 5, 15, 30, 60))
        ident = self._render_local_cloud_batch()
        cloud = self.app.cloud
        observed = []

        orig_retry = cloud._retry

        def spy_retry(job_id, exc):
            ok = orig_retry(job_id, exc)
            if ok:
                snap = next(j for j in self.app.progress_state()['cloudJobs'] if j['exportId'] == job_id)
                observed.append((snap['upload'], snap['retryAttempt'], snap['retryAt'], snap['message']))
            return ok

        with patch.object(cloud, 'retry_delays', (0.01, 0.02, 0.03)), \
                patch.object(cloud, '_retry', side_effect=spy_retry), \
                patch.object(cloud, 'session', side_effect=ConnectionError('network down')):
            cloud.schedule(ident)
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                job = cloud.jobs[ident]
                if job['upload'] == 'failed' and cloud.active is None and not cloud.retry_timers:
                    break
                time.sleep(0.01)

        self.assertEqual(cloud.jobs[ident]['upload'], 'failed')
        self.assertIsNone(cloud.jobs[ident]['retryAt'])
        self.assertEqual([row[1] for row in observed], [1, 2, 3])
        for upload_state, attempt, retry_at, msg in observed:
            self.assertEqual(upload_state, 'retrying')
            self.assertIsInstance(attempt, int)
            self.assertIsInstance(retry_at, float)
            self.assertIn('network down', msg)

    def test_confirmed_growth_resets_retry_attempt_immediately(self):
        ident = self._render_local_cloud_batch()
        cloud = self.app.cloud
        cloud.update(ident, retryAttempt=4, upload='running')
        lines = [
            json.dumps({'confirmed': 1, 'completeSets': 0, 'partialSets': 1}) + '\n',
            json.dumps({'error': 'read ECONNABORTED'}) + '\n',
        ]
        proc = FakeProcess(lines, returncode=1)
        with self.assertRaises(RetryableUploadError):
            cloud._read_upload(ident, proc)
        self.assertEqual(cloud.jobs[ident]['confirmed'], 1)
        self.assertEqual(cloud.jobs[ident]['retryAttempt'], 0)

    def test_error_classification_retryable_vs_non_retryable(self):
        ident = self._render_local_cloud_batch()
        cloud = self.app.cloud

        retryable_cases = [
            {'error': '请求失败 408', 'status': 408},
            {'error': '请求失败 429', 'status': 429},
            {'error': '存储返回 HTTP 500', 'status': 500},
            {'error': '请求失败 502', 'status': 502},
            {'error': '存储返回 HTTP 503', 'status': 503},
            {'error': '504 Gateway Timeout', 'status': 504},
            {'error': 'read ECONNABORTED'},
            {'error': 'socket hang up'},
            {'error': 'Client network socket disconnected before secure TLS connection was established'},
            {'error': 'ERR_STREAM_PREMATURE_CLOSE'},
            {'error': 'connect ECONNRESET'},
            {'error': 'connect ETIMEDOUT'},
            {'error': 'getaddrinfo ENOTFOUND api.example.com'},
            {'error': 'getaddrinfo EAI_AGAIN api.example.com'},
            {'error': 'UND_ERR_CONNECT_TIMEOUT'},
            {'error': '上传服务连接超时，请稍后重试'},
            None,  # process exited non-zero without error json
        ]
        for payload in retryable_cases:
            with self.subTest(retryable=payload):
                lines = [json.dumps(payload) + '\n'] if payload is not None else []
                with self.assertRaises(RetryableUploadError):
                    cloud._read_upload(ident, FakeProcess(lines, returncode=1))

        non_retryable_cases = [
            {'error': '本批成品已被替换'},
            {'error': '本批文件已缺失或变化'},
            {'error': '成品发生变化，请检查本批记录'},
            {'error': 'ENOENT: no such file or directory'},
            {'error': 'EACCES: permission denied'},
            {'error': '无上传权限'},
            {'error': '上传包参数无效'},
            {'error': '请求失败 400', 'status': 400},
            {'error': 'HTTP 403 Forbidden', 'status': 403},
            {'error': '存储拒绝上传授权（HTTP 401），请检查存储签名或权限', 'status': 401, 'kind': 'auth'},
        ]
        for payload in non_retryable_cases:
            with self.subTest(non_retryable=payload):
                lines = [json.dumps(payload) + '\n']
                with self.assertRaises(ValueError):
                    cloud._read_upload(ident, FakeProcess(lines, returncode=1))

    # --- 2. Token 20 小时过期自动刷新 ---

    def test_call_classifies_401_and_expired_403_as_auth_expired(self):
        cloud = self.app.cloud

        def make_http_err(code, body_dict):
            raw = json.dumps(body_dict).encode('utf-8')
            return urlerror.HTTPError(cloud.api + '/api/test', code, 'err', {}, io.BytesIO(raw))

        with patch('cloud_export.request.urlopen', side_effect=make_http_err(401, {'error': '未登录'})):
            with self.assertRaises(AuthExpiredUploadError):
                cloud._call('test')

        with patch('cloud_export.request.urlopen', side_effect=make_http_err(403, {'error': 'Token expired'})):
            with self.assertRaises(AuthExpiredUploadError):
                cloud._call('test')

        with patch('cloud_export.request.urlopen', side_effect=make_http_err(403, {'error': 'Unauthorized session'})):
            with self.assertRaises(AuthExpiredUploadError):
                cloud._call('test')

        with patch('cloud_export.request.urlopen', side_effect=make_http_err(403, {'error': '无上传权限'})):
            with self.assertRaises(ValueError):
                cloud._call('test')

        with patch('cloud_export.request.urlopen', side_effect=make_http_err(503, {'error': 'busy'})):
            with self.assertRaises(RetryableUploadError):
                cloud._call('test')

    def test_transfer_auto_refreshes_expired_token_and_resumes_upload(self):
        ident = self._render_local_cloud_batch()
        cloud = self.app.cloud
        operator = cloud.jobs[ident]['operatorId']
        cloud.sessions[operator] = (time.monotonic(), {'token': 'stale-token', 'user': {'id': operator}})

        fresh_session = {'token': 'fresh-token', 'user': {'id': operator}}
        seen_tokens = []
        processes = []

        def fake_call(endpoint, payload=None):
            return fresh_session

        def fake_start(job_id, folder):
            sess = cloud.session(operator)
            seen_tokens.append(sess['token'])
            if sess['token'] == 'stale-token':
                proc = FakeProcess([json.dumps({'error': '登录已过期', 'status': 401}) + '\n'], returncode=1)
            else:
                _write_valid_receipt(cloud, job_id)
                proc = FakeProcess([json.dumps({'confirmed': 9, 'completeSets': 3, 'partialSets': 0}) + '\n'], returncode=0)
            cloud.process = proc
            processes.append(proc)
            return proc

        with patch.object(cloud, '_call', side_effect=fake_call) as call_mock, \
                patch.object(cloud, '_start_upload', side_effect=fake_start), \
                patch.object(cloud, 'auth_refresh_delay', 0):
            cloud._transfer(ident)

        self.assertEqual(seen_tokens, ['stale-token', 'fresh-token'])
        self.assertEqual(call_mock.call_count, 1)
        self.assertEqual(cloud.sessions[operator][1]['token'], 'fresh-token')
        self.assertEqual(cloud.jobs[ident]['upload'], 'ready')
        self.assertTrue(Path(cloud.jobs[ident]['workbookPath']).is_file())
        self.assertEqual(len(processes), 2)

    def test_auth_refresh_is_bounded_and_manual_retry_invalidates_cached_session(self):
        ident = self._render_local_cloud_batch()
        cloud = self.app.cloud
        operator = cloud.jobs[ident]['operatorId']
        cloud.sessions[operator] = (time.monotonic(), {'token': 'bad-token', 'user': {'id': operator}})
        attempts = 0

        def always_401(job_id, folder):
            nonlocal attempts
            attempts += 1
            cloud.session(operator)
            proc = FakeProcess([json.dumps({'error': '请求失败 401', 'status': 401}) + '\n'], returncode=1)
            cloud.process = proc
            return proc

        with patch.object(cloud, '_call', return_value={'token': 'still-bad', 'user': {'id': operator}}), \
                patch.object(cloud, '_start_upload', side_effect=always_401), \
                patch.object(cloud, 'auth_refresh_delay', 0):
            cloud._transfer(ident)

        self.assertEqual(attempts, cloud.max_auth_refreshes + 1)
        self.assertEqual(cloud.jobs[ident]['upload'], 'failed')
        self.assertIn('401', cloud.jobs[ident]['message'])

        # Re-seed cached token and verify manual retry clears it before scheduling.
        cloud.sessions[operator] = (time.monotonic(), {'token': 'cached-stale', 'user': {'id': operator}})
        with patch.object(cloud, 'schedule') as sched:
            cloud.command(ident, 'retry')
        sched.assert_called_once_with(ident)
        self.assertNotIn(operator, cloud.sessions)

    # --- 3. 上传子进程超时强杀防队列死锁 + finish_shutdown 30s 上限与等待 cleanup_threads ---

    def test_terminate_process_kills_stuck_child_and_dispatches_next_batch(self):
        first = self._render_local_cloud_batch()
        second = self._render_local_cloud_batch()
        cloud = self.app.cloud

        stuck = FakeProcess([], returncode=1, pid=42424, hang_terminate=True, hang_exit=True)
        dispatched = []
        second_done = threading.Event()

        def fake_start(job_id, folder):
            dispatched.append(job_id)
            if job_id == first:
                cloud.process = stuck
                return stuck
            _write_valid_receipt(cloud, job_id)
            proc = FakeProcess([json.dumps({'confirmed': 9, 'completeSets': 3, 'partialSets': 0}) + '\n'], returncode=0)
            cloud.process = proc
            return proc

        orig_write = cloud._write_workbook

        def spy_write(job_id, folder):
            orig_write(job_id, folder)
            if job_id == second:
                second_done.set()

        with patch.object(cloud, 'retry_delays', ()), \
                patch.object(cloud, 'process_exit_timeout', 0.01), \
                patch.object(cloud, 'process_terminate_timeout', 0.01), \
                patch.object(cloud, '_start_upload', side_effect=fake_start), \
                patch.object(cloud, '_write_workbook', side_effect=spy_write), \
                patch('cloud_export.subprocess.run') as sub_run:
            with cloud.service.lock:
                cloud.waiting.extend([first, second])
                cloud._dispatch()
            self.assertTrue(second_done.wait(8.0), 'Second batch should be dispatched after stuck first child is killed')
            self._wait_idle()

        self.assertTrue(stuck.terminated)
        self.assertTrue(stuck.killed)
        if os.name == 'nt':
            self.assertTrue(
                any(call.args and call.args[0][:4] == ['taskkill', '/F', '/T', '/PID'] for call in sub_run.call_args_list),
                f'Expected Windows taskkill fallback, got: {sub_run.call_args_list}',
            )
        self.assertEqual(dispatched, [first, second])
        self.assertEqual(cloud.jobs[second]['upload'], 'ready')
        self.assertIsNone(cloud.active)

    def test_terminate_process_real_subprocess_cleanup(self):
        # Spawn a real Python child sleeping indefinitely and verify _terminate_process terminates it quickly.
        child = subprocess.Popen(
            [sys.executable, '-c', 'import time; time.sleep(60)'],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        try:
            self.app.cloud._terminate_process(child, timeout=1.0)
            self.assertIsNotNone(child.poll())
        finally:
            if child.poll() is None:
                child.kill()
                child.wait(timeout=3)

    def test_finish_shutdown_waits_for_cloud_cleanup_threads_and_enforces_timeout(self):
        class FakeServer:
            def __init__(self):
                self.called = threading.Event()

            def shutdown(self):
                self.called.set()

        # Case A: waits for cloud.cleanup_threads to finish
        srv_a = FakeServer()
        release = threading.Event()

        def short_cleanup():
            release.wait(2.0)
            self.app.cloud.cleanup_threads.pop('job-a', None)

        worker = threading.Thread(target=short_cleanup, daemon=True)
        self.app.cloud.cleanup_threads['job-a'] = worker
        worker.start()

        shutdown_thread = threading.Thread(target=workbench_server.finish_shutdown, args=(self.app, srv_a, 5.0), daemon=True)
        shutdown_thread.start()
        time.sleep(0.15)
        self.assertFalse(srv_a.called.is_set(), 'finish_shutdown must wait while cloud.cleanup_threads is active')
        release.set()
        shutdown_thread.join(timeout=3.0)
        self.assertTrue(srv_a.called.is_set())

        # Case B: enforces timeout even if cleanup_threads/active stays stuck
        srv_b = FakeServer()
        self.app.cloud.cleanup_threads['stuck'] = threading.Thread(target=lambda: None)
        try:
            t0 = time.monotonic()
            workbench_server.finish_shutdown(self.app, srv_b, timeout=0.25)
            elapsed = time.monotonic() - t0
            self.assertTrue(srv_b.called.is_set())
            self.assertGreaterEqual(elapsed, 0.2)
            self.assertLess(elapsed, 2.0)
        finally:
            self.app.cloud.cleanup_threads.pop('stuck', None)

    # --- 4. _has_valid_receipt 自愈 0 字节 / 损坏 urls.json ---

    def test_has_valid_receipt_cleans_zero_byte_and_corrupt_urls_json(self):
        ident = self._render_local_cloud_batch()
        cloud = self.app.cloud
        folder = cloud.root / ident

        # (a) 0-byte urls.json + stale urls.tmp
        (folder / 'urls.json').write_bytes(b'')
        (folder / 'urls.tmp').write_bytes(b'partial')
        self.assertFalse(cloud._has_valid_receipt(ident, folder))
        self.assertFalse((folder / 'urls.json').exists())
        self.assertFalse((folder / 'urls.tmp').exists())

        # (b) truncated JSON urls.json
        (folder / 'urls.json').write_text('{"exportId": "' + ident, encoding='utf-8')
        self.assertFalse(cloud._has_valid_receipt(ident, folder))
        self.assertFalse((folder / 'urls.json').exists())

        # (c) structurally incomplete rows -> cleaned and regenerated during _transfer
        (folder / 'urls.json').write_text(json.dumps({'exportId': ident, 'rows': []}), encoding='utf-8')
        started = []

        def fake_start(job_id, target_folder):
            started.append(job_id)
            self.assertFalse((target_folder / 'urls.json').exists())
            _write_valid_receipt(cloud, job_id)
            proc = FakeProcess([json.dumps({'confirmed': 9, 'completeSets': 3, 'partialSets': 0}) + '\n'], returncode=0)
            cloud.process = proc
            return proc

        with patch.object(cloud, '_start_upload', side_effect=fake_start):
            cloud._transfer(ident)
        self.assertEqual(started, [ident])
        self.assertEqual(cloud.jobs[ident]['upload'], 'ready')
        self.assertTrue(cloud._has_valid_receipt(ident, folder))

    # --- 5. Excel 被占用短重试 + 契约提示 + 非本地后台清理释放上传通道 ---

    def test_excel_locked_short_retry_and_contract_message(self):
        self.assertEqual(CloudExports.excel_retry_delays, (0.3, 0.8))
        ident = self._render_local_cloud_batch()
        cloud = self.app.cloud
        _write_valid_receipt(cloud, ident)

        # Case A: locked persistently -> stays upload='failed', deliveryStage='excel', exact contract message
        with patch.object(cloud, 'excel_retry_delays', (0.01, 0.02)), \
                patch('cloud_export.assemble', side_effect=PermissionError('locked by WPS')) as mocked:
            cloud._transfer(ident)
        self.assertEqual(mocked.call_count, 3)
        job = cloud.jobs[ident]
        self.assertEqual(job['upload'], 'failed')
        self.assertEqual(job['deliveryStage'], 'excel')
        self.assertEqual(job['message'], EXCEL_LOCKED_MESSAGE)
        self.assertEqual(
            job['message'],
            '图片已全部上传到云图，但汇总表格正被 Excel/WPS 占用；请关闭表格后点击“仅重新生成表格”。',
        )

        # Case B: transient PermissionError resolves on 3rd attempt -> upload='ready'
        real_assemble = cloud_export.assemble
        attempts = {'count': 0}

        def flaky_assemble(*args, **kwargs):
            attempts['count'] += 1
            if attempts['count'] <= 2:
                raise PermissionError('temporarily locked')
            return real_assemble(*args, **kwargs)

        with patch.object(cloud, 'excel_retry_delays', (0.01, 0.01)), \
                patch('cloud_export.assemble', side_effect=flaky_assemble):
            cloud._transfer(ident)
        self.assertEqual(attempts['count'], 3)
        self.assertEqual(cloud.jobs[ident]['upload'], 'ready')
        self.assertTrue(Path(cloud.jobs[ident]['workbookPath']).is_file())

    def test_non_local_cleanup_runs_in_background_and_releases_upload_channel(self):
        first = self._render_non_local_cloud_batch('prod-1')
        second = self._render_non_local_cloud_batch('prod-2')
        cloud = self.app.cloud
        _write_valid_receipt(cloud, first)
        _write_valid_receipt(cloud, second)

        cleanup_entered = threading.Event()
        cleanup_release = threading.Event()
        second_started = threading.Event()
        orig_cleanup = cloud_export.Ledger.cleanup

        def gated_cleanup(ledger_self, *args, **kwargs):
            if ledger_self.folder.name == first:
                cleanup_entered.set()
                self.assertTrue(cleanup_release.wait(8.0), 'Cleanup was not released')
            return orig_cleanup(ledger_self, *args, **kwargs)

        orig_write = cloud._write_workbook

        def spy_write(job_id, folder):
            if job_id == second:
                second_started.set()
            return orig_write(job_id, folder)

        with patch.object(cloud_export.Ledger, 'cleanup', gated_cleanup), \
                patch.object(cloud, '_write_workbook', side_effect=spy_write):
            with cloud.service.lock:
                cloud.waiting.extend([first, second])
                cloud._dispatch()
            self.assertTrue(cleanup_entered.wait(5.0))
            self.assertIn(first, cloud.cleanup_threads)
            # Second batch MUST run while first batch's background cleanup is still blocked!
            self.assertTrue(second_started.wait(5.0), 'Upload channel must be freed before first cleanup finishes')
            self.assertEqual(cloud.jobs[first]['upload'], 'ready')
            cleanup_release.set()

            deadline = time.monotonic() + 8.0
            while time.monotonic() < deadline:
                if (cloud.active is None and not cloud.cleanup_threads
                        and cloud.jobs[first].get('cleanup') == 'done'
                        and cloud.jobs[second].get('cleanup') == 'done'):
                    break
                time.sleep(0.02)

        self.assertEqual(cloud.jobs[first]['cleanup'], 'done')
        self.assertEqual(cloud.jobs[second]['cleanup'], 'done')
        self.assertEqual(cloud.cleanup_threads, {})

    # --- 6. 队列防幽灵重试 + 高频写盘节流 ---

    def test_queue_remove_blocks_cloud_job_in_retry_timers(self):
        with patch.object(self.app.cloud, 'schedule'), \
                patch.object(self.app.cloud, '_call', side_effect=AssertionError('no network')):
            req_id = str(uuid.uuid4())
            added = self.app.queue.add(dict(
                request_id=req_id,
                ids=['a'],
                input=str(self.source),
                output=str(self.output),
                settings=self.settings,
                cloud={'product': 'ghost-guard'},
                auto_start=True,
            ))
            self._wait_idle()

        queue_id = added['id']
        cloud_id = added['cloudId']
        timer = threading.Timer(600, lambda: self.fail('Ghost retry timer must never fire'))
        timer.daemon = True
        timer.start()
        self.addCleanup(timer.cancel)
        self.app.cloud.retry_timers[cloud_id] = timer
        self.app.cloud.update(cloud_id, upload='retrying', retryAttempt=1, retryAt=time.time() + 600)

        with self.assertRaisesRegex(ValueError, '请先暂停或完成本批云图上传'):
            self.app.queue.command('remove', queue_id)

        # After pausing the cloud job, retry timer is cancelled and queue removal succeeds.
        self.app.cloud.command(cloud_id, 'pause')
        self.assertNotIn(cloud_id, self.app.cloud.retry_timers)
        self.app.queue.command('remove', queue_id)
        self.assertFalse(any(j['id'] == queue_id for j in self.app.queue.jobs))

    def test_cloud_update_throttles_frequent_progress_writes_and_persists_state_changes(self):
        self.assertEqual(CloudExports.persist_interval, 0.8)
        ident = self._render_local_cloud_batch()
        cloud = self.app.cloud
        status_path = cloud.root / ident / 'status.json'
        writes = []
        real_write = engine.write_json

        def counting_write(path, data):
            if Path(path) == status_path:
                writes.append((data.get('confirmed'), data.get('upload')))
            return real_write(path, data)

        with patch.object(cloud, 'persist_interval', 0.15), \
                patch.object(engine, 'write_json', side_effect=counting_write):
            cloud.update(ident, upload='running')  # state change -> immediate write (1)
            writes.clear()
            for i in range(1, 10):
                cloud.update(ident, persist=False, confirmed=i)
            # Rapid persist=False updates within 0.15s should be throttled (0 disk writes)
            self.assertEqual(cloud.jobs[ident]['confirmed'], 9)
            self.assertEqual(len(writes), 0)

            # After interval elapses, persist=False flushes to disk once
            time.sleep(0.18)
            cloud.update(ident, persist=False, confirmed=10)
            self.assertEqual(len(writes), 1)
            self.assertEqual(writes[-1][0], 10)

            # State change with persist=False flushes IMMEDIATELY even inside throttle window
            cloud.update(ident, persist=False, upload='assembling', deliveryStage='excel')
            self.assertEqual(len(writes), 2)
            self.assertEqual(writes[-1][1], 'assembling')

            # Explicit persist=True flushes IMMEDIATELY even inside throttle window
            cloud.update(ident, persist=True, confirmed=11)
            self.assertEqual(len(writes), 3)
            self.assertEqual(writes[-1][0], 11)

    # --- 7. 删批次有界并发核验 + 自底向上安全清理空子目录 ---

    def test_batch_delete_parallel_inventory_and_safe_empty_subdir_cleanup(self):
        # Create a cloud-local batch so we verify spool.sqlite3 / urls.json stay untouched too
        ident = self._render_local_cloud_batch()
        folder = self.app.cloud.root / ident
        _write_valid_receipt(self.app.cloud, ident)
        group = Path(self.app.history[0]['path'])

        # Add a user file in one product dir (001) and an unrelated empty dir, keep 002 & 003 purely batch-owned
        retained_note = group / '001' / 'keep.txt'
        retained_note.write_text('keep me', encoding='utf-8')
        user_empty = group / 'user_empty_dir'
        user_empty.mkdir()

        # Verify bounded parallel execution in _inventory
        thread_ids = set()
        real_verify = batch_delete._verified_file
        barrier_lock = threading.Lock()

        def spy_verify(target, identity, digest, *, delete=False):
            if not delete:
                with barrier_lock:
                    thread_ids.add(threading.get_ident())
                time.sleep(0.03)
            return real_verify(target, identity, digest, delete=delete)

        with patch.object(batch_delete, '_verified_file', side_effect=spy_verify):
            report = self.app.batch_cleanup.preview(str(group))

        self.assertGreater(len(thread_ids), 1, 'Expected parallel verification across multiple worker threads')
        self.assertEqual(report['deleteCount'], 9)
        self.assertEqual(report['keepCount'], 1)

        reply = self.app.batch_cleanup.delete(report['path'], report['token'])
        self.assertEqual(reply['deletedCount'], 9)

        # Emptied batch subdirs 002 & 003 must be cleaned up!
        self.assertFalse((group / '002').exists())
        self.assertFalse((group / '003').exists())
        # Non-empty subdir 001 (with retained_note) MUST remain!
        self.assertTrue((group / '001').is_dir())
        self.assertTrue(retained_note.is_file())
        # Batch root itself and unrelated user empty dir MUST remain!
        self.assertTrue(group.is_dir())
        self.assertTrue(user_empty.is_dir())
        # Cloud ledger & receipt MUST remain untouched!
        self.assertTrue((folder / 'spool.sqlite3').is_file())
        self.assertTrue((folder / 'urls.json').is_file())

    def test_batch_delete_nested_empty_subdirs_cleaned_bottom_up_without_touching_junction(self):
        # Verify real batch deletion preserves a junction while removing emptied batch subdirs
        self.app.batch(['a'], self.source, self.output, self.settings)
        self._wait_idle()
        group = Path(self.app.history[0]['path'])
        self.assertTrue((group / '001').is_dir())
        self.assertTrue((group / '002').is_dir())
        self.assertTrue((group / '003').is_dir())

        if os.name == 'nt':
            import _winapi
            foreign = self.root / 'outside-junction-target'
            (group / '003').rename(foreign)
            _winapi.CreateJunction(str(foreign), str(group / '003'))
            self.addCleanup(lambda: (group / '003').rmdir() if (group / '003').is_junction() else None)

        report = self.app.batch_cleanup.preview(str(group))
        self.app.batch_cleanup.delete(report['path'], report['token'])

        self.assertFalse((group / '001').exists())
        self.assertFalse((group / '002').exists())
        self.assertTrue(group.is_dir())
        if os.name == 'nt':
            self.assertTrue((group / '003').is_junction())
            self.assertEqual(len(list(foreign.rglob('*.png'))), 3)

        # Also directly verify multi-level bottom-up cleanup inside a batch root (a/b/c -> a/b -> a)
        # while protecting root itself, .套图批次, non-empty branches, and protected paths.
        batch_root = (self.output / '高速套图_nested_test').resolve()
        deep = batch_root / 'lvl1' / 'lvl2' / 'lvl3'
        deep.mkdir(parents=True)
        keep_branch = batch_root / 'keep1' / 'keep2'
        keep_branch.mkdir(parents=True)
        (keep_branch / 'stay.txt').write_text('keep', encoding='utf-8')
        flat_meta = batch_root / batch_delete.FLAT / '1'
        flat_meta.mkdir(parents=True)

        targets = [deep / '01.jpg', keep_branch / '01.jpg', flat_meta / '01.jpg']
        self.app.batch_cleanup._cleanup_empty_dirs(targets, [batch_root], set())

        self.assertFalse((batch_root / 'lvl1').exists())
        self.assertTrue(keep_branch.is_dir())
        self.assertTrue((keep_branch / 'stay.txt').is_file())
        self.assertTrue(flat_meta.is_dir())
        self.assertTrue(batch_root.is_dir())

    # --- 8. NumPy 2.x 兼容 (quilt_warp.py) ---

    def test_quilt_warp_raster_triangle_numpy2_compatible_without_warnings(self):
        umaps = np.zeros((1, 16, 16), dtype=np.float32)
        vmaps = np.zeros_like(umaps)
        owners = np.zeros((1, 16, 16), dtype=bool)
        uv = np.array([[0.0, 0.0], [1.0, 0.0], [0.0, 1.0]], dtype=np.float64)

        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter('always')
            ccw = np.array([[2.0, 2.0], [10.0, 2.0], [2.0, 10.0]], dtype=np.float64)
            folded_ccw = quilt_warp._raster_triangle(ccw, uv, umaps, vmaps, owners, [(0.5, 0.5)])
            cw = np.array([[2.0, 2.0], [2.0, 10.0], [10.0, 2.0]], dtype=np.float64)
            folded_cw = quilt_warp._raster_triangle(cw, uv, umaps, vmaps, owners, [(0.5, 0.5)])
            collinear = np.array([[0.0, 0.0], [5.0, 5.0], [10.0, 10.0]], dtype=np.float64)
            folded_deg = quilt_warp._raster_triangle(collinear, uv, umaps, vmaps, owners, [(0.5, 0.5)])

        dep_warnings = [w for w in caught if issubclass(w.category, DeprecationWarning)]
        self.assertEqual(dep_warnings, [], f'Unexpected DeprecationWarnings: {dep_warnings}')
        self.assertFalse(folded_ccw)
        self.assertTrue(folded_cw)
        self.assertFalse(folded_deg)
        self.assertTrue(owners.any())

    # --- 阶段 2 交叉复核回归测试 ---

    def test_hold_timeout_force_kills_stuck_child_and_handles_closed_stdin(self):
        ident = self._render_local_cloud_batch()
        cloud = self.app.cloud
        # Spawn a real Python child that ignores stdin 'pause\n' and stays silent/alive.
        child = subprocess.Popen(
            [sys.executable, '-u', '-c', 'import time; time.sleep(60)'],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        self.addCleanup(lambda: child.kill() if child.poll() is None else None)

        started = threading.Event()
        finished = threading.Event()

        def fake_start(job_id, folder):
            with cloud.service.lock:
                cloud.update(job_id, upload='running', deliveryStage='upload', message='')
                cloud.process = child
            started.set()
            return child

        with patch.object(cloud, 'process_exit_timeout', 0.15), \
                patch.object(cloud, 'process_terminate_timeout', 0.5), \
                patch.object(cloud, 'stall_timeout', 30.0), \
                patch.object(cloud, '_start_upload', side_effect=fake_start):
            def run_transfer():
                cloud._transfer(ident)
                finished.set()

            cloud.active = ident
            t = threading.Thread(target=run_transfer, daemon=True)
            t.start()
            self.assertTrue(started.wait(3.0))
            # Close stdin beforehand so hold() also exercises the ValueError guard.
            child.stdin.close()
            cloud.hold(ident)
            self.assertTrue(finished.wait(5.0), 'hold() timeout timer must break blocked stdout read')
            t.join(timeout=2.0)

        self.assertIsNotNone(child.poll())
        self.assertEqual(cloud.jobs[ident]['upload'], 'paused')
        self.assertIsNone(cloud.active)
        self.assertEqual(cloud._pause_timers, {})

    def test_read_upload_stall_watchdog_breaks_hung_stdout_and_resets_on_output(self):
        ident = self._render_local_cloud_batch()
        cloud = self.app.cloud
        cloud.update(ident, upload='running')

        # Part A: hung stdout with no output beyond stall_timeout -> force killed & RetryableUploadError
        hung_child = subprocess.Popen(
            [sys.executable, '-u', '-c', 'import json, time; print(json.dumps({"confirmed": 1, "completeSets": 0, "partialSets": 1}), flush=True); time.sleep(60)'],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        self.addCleanup(lambda: hung_child.kill() if hung_child.poll() is None else None)
        cloud.process = hung_child
        with patch.object(cloud, 'stall_timeout', 0.2), \
                patch.object(cloud, 'process_terminate_timeout', 0.5):
            with self.assertRaisesRegex(RetryableUploadError, '长时间无输出'):
                cloud._read_upload(ident, hung_child)
        self.assertIsNotNone(hung_child.poll())

        # Part B: healthy child emitting every 0.06s for 0.3s survives stall_timeout=0.18
        healthy_script = (
            'import json, time\n'
            'for i in range(1, 6):\n'
            '    print(json.dumps({"confirmed": i, "completeSets": 0, "partialSets": 1}), flush=True)\n'
            '    time.sleep(0.06)\n'
        )
        healthy_child = subprocess.Popen(
            [sys.executable, '-u', '-c', healthy_script],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        self.addCleanup(lambda: healthy_child.kill() if healthy_child.poll() is None else None)
        cloud.process = healthy_child
        with patch.object(cloud, 'stall_timeout', 0.25):
            cloud._read_upload(ident, healthy_child)
        self.assertEqual(healthy_child.returncode, 0)
        self.assertEqual(cloud.jobs[ident]['confirmed'], 5)

    def test_finish_shutdown_kills_stuck_process_early_while_waiting_for_cleanup(self):
        class FakeServer:
            def __init__(self):
                self.called = threading.Event()

            def shutdown(self):
                self.called.set()

        srv = FakeServer()
        stuck = FakeProcess([], returncode=1, pid=51515, hang_terminate=False)
        cleanup_done = threading.Event()

        def cleanup_worker():
            time.sleep(0.25)
            with self.app.lock:
                self.app.cloud.cleanup_threads.pop('clean-job', None)
            cleanup_done.set()

        w = threading.Thread(target=cleanup_worker, daemon=True)
        with self.app.lock:
            self.app.cloud.process = stuck
            self.app.cloud.cleanup_threads['clean-job'] = w
        w.start()

        with patch.object(self.app.cloud, 'process_exit_timeout', 0.05):
            workbench_server.finish_shutdown(self.app, srv, timeout=3.0)

        self.assertTrue(stuck.terminated, 'Stuck upload process must be terminated after process_exit_timeout')
        self.assertIsNone(self.app.cloud.process)
        self.assertTrue(cleanup_done.is_set(), 'finish_shutdown must still wait for cleanup_threads before shutdown')
        self.assertTrue(srv.called.is_set())

    def test_has_valid_receipt_does_not_delete_urls_json_on_transient_oserror(self):
        ident = self._render_local_cloud_batch()
        cloud = self.app.cloud
        folder = cloud.root / ident
        _write_valid_receipt(cloud, ident)
        urls_path = folder / 'urls.json'
        original_bytes = urls_path.read_bytes()

        real_read_bytes = Path.read_bytes

        def flaky_read_bytes(p, *args, **kwargs):
            if p == urls_path:
                raise PermissionError('Antivirus briefly locking urls.json')
            return real_read_bytes(p, *args, **kwargs)

        with patch.object(Path, 'read_bytes', flaky_read_bytes):
            with self.assertRaises(RetryableUploadError):
                cloud._has_valid_receipt(ident, folder)

        # urls.json MUST remain untouched on transient OSError!
        self.assertTrue(urls_path.is_file())
        self.assertEqual(urls_path.read_bytes(), original_bytes)

    def test_is_auth_error_tightened_against_false_positives(self):
        false_cases = [
            ('本批文件已缺失或变化: C:/art/SKU-401/01.jpg', None, None),
            ('SKU-401 上传异常', 500, None),
            ('上传签名已过期', 403, 'signature-expired'),
            ('上传签名已过期', 403, None),
            ('存储拒绝上传授权（HTTP 401），请检查存储签名或权限', 401, 'auth'),
            ('您的套餐已过期，无权上传', 403, None),
            ('账号已禁用', 403, None),
            ('无上传权限', 403, None),
            ('deviceProof mismatch', 403, None),
            ('local error 401', 401, 'local'),
        ]
        for detail, status, kind in false_cases:
            with self.subTest(expected_false=(detail, status, kind)):
                self.assertFalse(CloudExports._is_auth_error(detail, status=status, kind=kind))

        true_cases = [
            ('请求失败 401', None, None),
            ('云图服务：401', None, None),
            ('登录已过期', None, None),
            ('未登录', 401, None),
            ('Token expired', 403, None),
            ('会话已过期', 403, None),
            ('HTTP 403 Unauthorized', None, None),
        ]
        for detail, status, kind in true_cases:
            with self.subTest(expected_true=(detail, status, kind)):
                self.assertTrue(CloudExports._is_auth_error(detail, status=status, kind=kind))

    def test_cleanup_empty_dirs_swallows_value_error_and_completes_delete(self):
        self.app.batch(['a'], self.source, self.output, self.settings)
        self._wait_idle()
        group = Path(self.app.history[0]['path'])
        report = self.app.batch_cleanup.preview(str(group))

        real_pin = batch_delete._pin_parents

        def fail_pin_in_cleanup(stack, path):
            # Trigger ValueError only during empty dir cleanup (after files are deleted)
            if not list(group.rglob('*.png')):
                raise ValueError('目录包含链接或路径已经改变')
            return real_pin(stack, path)

        with patch.object(batch_delete, '_pin_parents', side_effect=fail_pin_in_cleanup):
            reply = self.app.batch_cleanup.delete(report['path'], report['token'])

        self.assertTrue(reply['ok'])
        self.assertEqual(reply['deletedCount'], 9)
        self.assertFalse(self.app.history)

    def test_stop_closing_flushes_dirty_jobs_safely_on_oserror(self):
        ident = self._render_local_cloud_batch()
        cloud = self.app.cloud
        cloud.update(ident, upload='running')
        cloud.update(ident, persist=False, confirmed=3)
        self.assertIn(ident, cloud._dirty_jobs)

        with patch.object(engine, 'write_json', side_effect=OSError('simulated disk full')):
            cloud.stop(closing=True)
        self.assertNotIn(ident, cloud._dirty_jobs)


if __name__ == '__main__':
    unittest.main()

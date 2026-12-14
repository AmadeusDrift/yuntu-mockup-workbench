import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch


class BackendProcessTests(unittest.TestCase):
    def backend(self):
        self.assertIsNotNone(importlib.util.find_spec('backend_process'), '缺少工作台后台入口')
        import backend_process
        return backend_process

    def test_ignores_discovery_record_for_another_profile(self):
        module = self.backend()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            wrong = {'url': 'http://127.0.0.1:12345', 'dataRoot': str(root / 'other'),
                     'instanceId': 'a' * 32, 'pid': 100, 'version': '1.0.9'}
            (root / 'server.json').write_text(json.dumps(wrong), encoding='utf-8')
            with patch.object(module, 'request') as request:
                self.assertIsNone(module.discover(root))
                request.assert_not_called()

    def test_attaches_to_matching_backend_and_rejects_version_mismatch(self):
        module = self.backend()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            record = {'url': 'http://127.0.0.1:12345', 'dataRoot': str(root.resolve()),
                      'instanceId': 'b' * 32, 'pid': 101, 'version': '1.0.8'}
            (root / 'server.json').write_text(json.dumps(record), encoding='utf-8')
            with patch.object(module, 'request', return_value=record), patch.object(module, 'start') as start:
                self.assertEqual(module.ensure_backend(root, '1.0.8'), record)
                with self.assertRaisesRegex(RuntimeError, '1.0.8'):
                    module.ensure_backend(root, '1.0.9')
                start.assert_not_called()

    def test_install_update_holds_all_profiles_using_same_package(self):
        module = self.backend()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            program = root / 'installation'
            program.mkdir()
            executable = program / '套图工作台.exe'
            executable.touch()
            with patch.object(module, 'EXECUTABLE', executable):
                module.hold_update(root / 'profile-a', install_root=program)
                self.assertTrue(module.updating(root / 'profile-b'))
                module.release_update(root / 'profile-a', install_root=program)
                self.assertFalse(module.updating(root / 'profile-b'))

    def test_update_lock_binds_live_pid_and_auto_cleans_dead_pid(self):
        module = self.backend()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            program = root / 'installation'
            program.mkdir()
            executable = program / '套图工作台.exe'
            executable.touch()
            profile = root / 'profile'
            profile.mkdir()

            with patch.object(module, 'EXECUTABLE', executable):
                # Alive PID keeps lock active.
                module.hold_update(profile, install_root=program, ttl=600, pid=os.getpid(), phase='installer')
                self.assertTrue(module.updating(profile))
                marker = json.loads((profile / 'backend-update.json').read_text(encoding='utf-8'))
                self.assertEqual(marker['pid'], os.getpid())
                self.assertEqual(marker['phase'], 'installer')

                # Spawn a short-lived process and wait for it to exit so its PID is genuinely dead.
                exited = subprocess.Popen([sys.executable, '-I', '-X', 'utf8', '-B', '-c', 'pass'])
                exited.wait(timeout=10)
                dead_pid = exited.pid

                module.release_update(profile, install_root=program, owner_pid=os.getpid())
                module.hold_update(profile, install_root=program, ttl=600, pid=dead_pid, phase='installer')
                self.assertFalse(module.updating(profile))
                self.assertFalse((profile / 'backend-update.json').exists(), 'stale profile lock must be deleted')
                self.assertFalse((program / module.INSTALL_UPDATE_MARKER).exists(), 'stale install lock must be deleted')

    def test_legacy_marker_without_pid_is_backward_compatible_and_expired_auto_cleans(self):
        module = self.backend()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            marker_path = root / 'backend-update.json'
            marker_path.write_text(json.dumps({'until': time.time() + 120}), encoding='utf-8')
            self.assertTrue(module.updating(root))
            self.assertTrue(marker_path.exists())

            # Expired handoff/legacy lock returns False and cleans up marker file.
            marker_path.write_text(json.dumps({'until': time.time() - 1, 'phase': 'handoff'}), encoding='utf-8')
            self.assertFalse(module.updating(root))
            self.assertFalse(marker_path.exists())

    def test_stop_for_update_cli_writes_short_handoff_ttl_and_hold_update_binds_pid(self):
        module = self.backend()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            script = Path(module.__file__).resolve()
            before = time.time()
            # Without --update-pid, --stop --for-update writes a 45s handoff lock.
            res = subprocess.run(
                [sys.executable, '-I', '-X', 'utf8', '-B', str(script), '--data-root', str(root), '--stop', '--for-update'],
                capture_output=True, text=True, encoding='utf-8', check=True,
            )
            self.assertEqual(json.loads(res.stdout)['ok'], True)
            marker = json.loads((root / 'backend-update.json').read_text(encoding='utf-8'))
            self.assertEqual(marker.get('phase'), 'handoff')
            self.assertNotIn('pid', marker)
            ttl = marker['until'] - before
            self.assertGreater(ttl, 20)
            self.assertLessEqual(ttl, 60)

            # With --update-pid (used by main.cjs during up-to-300s shutdown), TTL is 600s and bound to PID.
            res_stop_pid = subprocess.run(
                [sys.executable, '-I', '-X', 'utf8', '-B', str(script),
                 '--data-root', str(root), '--stop', '--for-update',
                 '--update-pid', str(os.getpid()), '--update-ttl', '600', '--update-phase', 'stopping'],
                capture_output=True, text=True, encoding='utf-8', check=True,
            )
            self.assertEqual(json.loads(res_stop_pid.stdout)['ok'], True)
            stopping_marker = json.loads((root / 'backend-update.json').read_text(encoding='utf-8'))
            self.assertEqual(stopping_marker['pid'], os.getpid())
            self.assertEqual(stopping_marker['phase'], 'stopping')
            self.assertGreater(stopping_marker['until'] - before, 500)

            # Refreshing lock via --hold-update binds PID and extends TTL.
            res2 = subprocess.run(
                [sys.executable, '-I', '-X', 'utf8', '-B', str(script),
                 '--data-root', str(root), '--hold-update', '--update-pid', str(os.getpid()), '--update-ttl', '600'],
                capture_output=True, text=True, encoding='utf-8', check=True,
            )
            self.assertEqual(json.loads(res2.stdout)['ok'], True)
            bound = json.loads((root / 'backend-update.json').read_text(encoding='utf-8'))
            self.assertEqual(bound['pid'], os.getpid())
            self.assertEqual(bound['phase'], 'installer')
            self.assertGreater(bound['until'] - before, 500)

    def test_release_update_respects_live_owner_pid_and_unowned_policy(self):
        module = self.backend()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            profile = root / 'profile'
            program = root / 'installation'
            profile.mkdir()
            program.mkdir()
            module.hold_update(profile, install_root=program, ttl=600, pid=os.getpid(), phase='install')

            # Another installer PID must NOT delete a live owner's markers.
            other_pid = os.getpid() + 999999
            self.assertEqual(module.find_live_update_owner(profile, install_root=program, exclude_pid=other_pid), os.getpid())
            self.assertIsNone(module.find_live_update_owner(profile, install_root=program, exclude_pid=os.getpid()))
            self.assertFalse(module.release_update(profile, install_root=program, owner_pid=other_pid, allow_unowned=True))
            self.assertTrue((profile / 'backend-update.json').exists())
            self.assertTrue((program / module.INSTALL_UPDATE_MARKER).exists())

            # The owning PID can release its own markers.
            self.assertTrue(module.release_update(profile, install_root=program, owner_pid=os.getpid(), allow_unowned=False))
            self.assertFalse((profile / 'backend-update.json').exists())
            self.assertFalse((program / module.INSTALL_UPDATE_MARKER).exists())

            # Unowned/legacy marker is preserved when allow_unowned=False and cleaned when allow_unowned=True.
            module.hold_update(profile, install_root=program, ttl=600)
            self.assertFalse(module.release_update(profile, install_root=program, owner_pid=other_pid, allow_unowned=False))
            self.assertTrue((profile / 'backend-update.json').exists())
            self.assertTrue(module.release_update(profile, install_root=program, owner_pid=other_pid, allow_unowned=True))
            self.assertFalse((profile / 'backend-update.json').exists())

    def test_process_b_cli_cannot_overwrite_or_clear_process_a_live_lock(self):
        module = self.backend()
        script = Path(module.__file__).resolve()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            program = root / 'installation'
            program.mkdir()
            profile = root / 'profile'
            profile.mkdir()

            # Process A (current live PID) acquires the update lock.
            pid_a = os.getpid()
            pid_b = pid_a + 999999
            module.hold_update(profile, install_root=program, ttl=600, pid=pid_a, phase='stopping')

            # Direct hold_update from Process B must be rejected and leave Process A's lock untouched.
            with self.assertRaisesRegex(RuntimeError, '套图工作台正在更新'):
                module.hold_update(profile, install_root=program, ttl=600, pid=pid_b, phase='stopping')
            self.assertEqual(json.loads((profile / 'backend-update.json').read_text(encoding='utf-8'))['pid'], pid_a)
            self.assertEqual(json.loads((program / module.INSTALL_UPDATE_MARKER).read_text(encoding='utf-8'))['pid'], pid_a)

            # CLI --stop --for-update --update-pid B must fail and leave Process A's lock untouched.
            proc_stop = subprocess.run(
                [sys.executable, '-I', '-X', 'utf8', '-B', str(script),
                 '--data-root', str(profile), '--stop', '--for-update', '--update-pid', str(pid_b)],
                capture_output=True, text=True, encoding='utf-8',
            )
            self.assertNotEqual(proc_stop.returncode, 0)
            self.assertIn('套图工作台正在更新', proc_stop.stderr)
            self.assertEqual(json.loads((profile / 'backend-update.json').read_text(encoding='utf-8'))['pid'], pid_a)

            # CLI --hold-update --update-pid B must fail and leave Process A's lock untouched.
            proc_hold = subprocess.run(
                [sys.executable, '-I', '-X', 'utf8', '-B', str(script),
                 '--data-root', str(profile), '--hold-update', '--update-pid', str(pid_b)],
                capture_output=True, text=True, encoding='utf-8',
            )
            self.assertNotEqual(proc_hold.returncode, 0)
            self.assertEqual(json.loads((profile / 'backend-update.json').read_text(encoding='utf-8'))['pid'], pid_a)

            # CLI --clear-update --update-pid B (and --clear-update without pid) must NOT delete Process A's live lock.
            for extra in (['--clear-update', '--update-pid', str(pid_b)], ['--clear-update']):
                proc_clear = subprocess.run(
                    [sys.executable, '-I', '-X', 'utf8', '-B', str(script), '--data-root', str(profile), *extra],
                    capture_output=True, text=True, encoding='utf-8', check=True,
                )
                self.assertEqual(json.loads(proc_clear.stdout)['ok'], True)
                self.assertTrue((profile / 'backend-update.json').exists(), f'{extra} must not delete live lock of PID A')
                self.assertEqual(json.loads((profile / 'backend-update.json').read_text(encoding='utf-8'))['pid'], pid_a)

            # While update_mutex is held by installer A, hold_update must reject even if markers aren't written yet.
            module.release_update(profile, install_root=program, owner_pid=pid_a)
            with module.update_mutex(program):
                with self.assertRaisesRegex(RuntimeError, '套图工作台正在更新'):
                    module.hold_update(profile, install_root=program, ttl=600, pid=pid_b, phase='stopping')
                self.assertFalse((profile / 'backend-update.json').exists())

            # Process A itself CAN clear its own lock via CLI --clear-update --update-pid A.
            module.hold_update(profile, ttl=600, pid=pid_a, phase='stopping')
            proc_clear_a = subprocess.run(
                [sys.executable, '-I', '-X', 'utf8', '-B', str(script),
                 '--data-root', str(profile), '--clear-update', '--update-pid', str(pid_a)],
                capture_output=True, text=True, encoding='utf-8', check=True,
            )
            self.assertEqual(json.loads(proc_clear_a.stdout)['ok'], True)
            self.assertFalse((profile / 'backend-update.json').exists())

    def test_process_alive_treats_access_denied_as_alive_on_windows(self):
        module = self.backend()
        if os.name != 'nt':
            self.skipTest('Windows-only Win32 OpenProcess check')
        import ctypes
        with patch.object(ctypes, 'WinDLL') as win_dll, patch.object(ctypes, 'get_last_error', return_value=5):
            win_dll.return_value.OpenProcess.return_value = 0
            self.assertTrue(module.process_alive(12345))
        with patch.object(ctypes, 'WinDLL') as win_dll, patch.object(ctypes, 'get_last_error', return_value=87):
            win_dll.return_value.OpenProcess.return_value = 0
            self.assertFalse(module.process_alive(12345))

    def test_isolated_utf8_flag_outputs_clean_chinese_runtime_error(self):
        module = self.backend()
        script = Path(module.__file__).resolve()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            module.hold_update(root, ttl=120, pid=os.getpid(), phase='installer')
            proc = subprocess.run(
                [sys.executable, '-I', '-X', 'utf8', '-B', str(script), '--data-root', str(root), '--version', '1.5.1'],
                capture_output=True,
                env={k: v for k, v in os.environ.items() if not k.startswith('PYTHON')},
            )
            self.assertNotEqual(proc.returncode, 0)
            decoded = proc.stderr.decode('utf-8', errors='strict')
            self.assertIn('套图工作台正在更新，请稍后重新连接。', decoded)
            self.assertNotIn('\ufffd', decoded)

    def test_start_and_server_choose_pass_utf8_flag_with_isolated_mode(self):
        module = self.backend()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            captured = []
            with patch.object(module.subprocess, 'Popen', side_effect=lambda cmd, **kw: captured.append(cmd)) as popen:
                module.start(root, '1.5.1')
            self.assertEqual(len(captured), 1)
            self.assertEqual(captured[0][1:5], ['-I', '-X', 'utf8', '-B'])

        server_path = Path(module.__file__).with_name('server.py')
        server_source = server_path.read_text(encoding='utf-8')
        self.assertIn("'-I', '-X', 'utf8', '-B', str(Path(__file__).with_name('choose.py'))", server_source)
        try:
            import server
        except ImportError:
            return
        captured_choose = []
        class FakeDone:
            returncode = 0
            stdout = '[]'
            stderr = ''
        with patch.object(server.subprocess, 'run', side_effect=lambda cmd, **kw: (captured_choose.append(cmd), FakeDone())[1]):
            self.assertEqual(server.choose('folder'), {'paths': []})
        self.assertEqual(captured_choose[0][1:5], ['-I', '-X', 'utf8', '-B'])

    def test_startup_timeout_reads_only_new_launch_log_and_redacts_all_secret_formats(self):
        module = self.backend()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            log_path = root / 'backend.log'
            log_path.write_text('RuntimeError: OLD_STALE_LOG_LINE_MUST_NOT_LEAK\n', encoding='utf-8')

            class FakeChild:
                def poll(self):
                    return None

            # Case 1: start() writes nothing new -> old log must NOT leak into timeout error.
            with patch.object(module, 'discover', return_value=None), \
                 patch.object(module, 'start', return_value=FakeChild()):
                with self.assertRaises(RuntimeError) as ctx_empty:
                    module.ensure_backend(root, '1.5.1', timeout=0.05)
            self.assertNotIn('OLD_STALE_LOG_LINE_MUST_NOT_LEAK', str(ctx_empty.exception))
            self.assertNotIn('最近日志：', str(ctx_empty.exception))

            # Case 2: start() appends new error lines containing JSON secrets (incl. single-quoted password & numeric token),
            # OAuth/Signature/Basic/Bearer Authorization, Proxy-Authorization, and multi-value Cookie.
            def fake_start_append(data_root, version):
                with (Path(data_root) / 'backend.log').open('a', encoding='utf-8') as stream:
                    stream.write(
                        'Traceback (most recent call last):\n'
                        '  File "server.py", line 18, in <module>\n'
                        '    boot()\n'
                        'RuntimeError: 端口绑定失败 {"token": 123456, "api_key": "ak_json_2", "secret": "sec_3", "password": "can\'t break \\"me\\"", "access_key": "AKIA999"}\n'
                        'Authorization: OAuth oauth_consumer_key="ck_secret", oauth_signature="oauth_sig_secret"\n'
                        'Authorization: Signature keyId="kid_secret", signature="sig_val_secret"\n'
                        'Proxy-Authorization: Basic cHJveHk6c2VjcmV0MTIz\n'
                        'Cookie: sid=cookie_secret_a; csrftoken=cookie_secret_b; session=cookie_secret_c\n'
                    )
                return FakeChild()

            with patch.object(module, 'discover', return_value=None), \
                 patch.object(module, 'start', side_effect=fake_start_append):
                with self.assertRaises(RuntimeError) as ctx:
                    module.ensure_backend(root, '1.5.1', timeout=0.05)
            message = str(ctx.exception)
            self.assertIn('工作台后台启动超时', message)
            self.assertIn('最近日志：', message)
            self.assertIn('端口绑定失败', message)
            self.assertNotIn('OLD_STALE_LOG_LINE_MUST_NOT_LEAK', message)
            for leaked in (
                '123456',
                'ak_json_2',
                'sec_3',
                "can't",
                'AKIA999',
                'ck_secret',
                'oauth_sig_secret',
                'kid_secret',
                'sig_val_secret',
                'cHJveHk6c2VjcmV0MTIz',
                'cookie_secret_a',
                'cookie_secret_b',
                'cookie_secret_c',
            ):
                self.assertNotIn(leaked, message, f'secret leaked: {leaked}')
            self.assertIn('[REDACTED]', message)

            # Case 3: >8192-byte Cookie line crossing the truncation window discards the partial first line so no cookie leaks.
            big_log = root / 'big-backend.log'
            giant_cookie = 'Cookie: ' + '; '.join(f'k{i}=HUGE_COOKIE_SECRET_{i:04d}' for i in range(450))
            self.assertGreater(len(giant_cookie.encode('utf-8')), 9000)
            big_log.write_text(giant_cookie + '\nRuntimeError: 实际启动失败原因\n', encoding='utf-8')
            summary_multi = module.read_log_tail_summary(big_log, start_offset=0)
            self.assertIn('实际启动失败原因', summary_multi)
            self.assertNotIn('HUGE_COOKIE_SECRET_', summary_multi)

            # Case 4: >8192-byte single line with NO newline after truncation returns empty instead of leaking headless tail.
            single_line_log = root / 'single-cookie.log'
            single_line_log.write_text(giant_cookie, encoding='utf-8')
            summary_single = module.read_log_tail_summary(single_line_log, start_offset=0)
            self.assertEqual(summary_single, '')


if __name__ == '__main__':
    unittest.main()

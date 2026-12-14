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

    def test_startup_timeout_includes_sanitized_backend_log_summary(self):
        module = self.backend()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            log_path = root / 'backend.log'
            log_path.write_text(
                'Traceback (most recent call last):\n'
                '  File "server.py", line 18, in <module>\n'
                '    boot()\n'
                'RuntimeError: 端口绑定失败 Authorization: Bearer super-secret-token-123\n',
                encoding='utf-8',
            )
            class FakeChild:
                def poll(self):
                    return None
            with patch.object(module, 'discover', return_value=None), \
                 patch.object(module, 'start', return_value=FakeChild()):
                with self.assertRaises(RuntimeError) as ctx:
                    module.ensure_backend(root, '1.5.1', timeout=0.05)
            message = str(ctx.exception)
            self.assertIn('工作台后台启动超时', message)
            self.assertIn('最近日志：', message)
            self.assertIn('端口绑定失败', message)
            self.assertNotIn('super-secret-token-123', message)
            self.assertIn('[REDACTED]', message)


if __name__ == '__main__':
    unittest.main()

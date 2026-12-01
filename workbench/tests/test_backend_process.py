import importlib.util
import json
import tempfile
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


if __name__ == '__main__':
    unittest.main()

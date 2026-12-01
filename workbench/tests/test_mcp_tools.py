import importlib.util
import tempfile
import unittest
from pathlib import Path

from PIL import Image
from service import Service


class AutomationToolsTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.app = Service(self.root)
        self.addCleanup(self.app.close)
        self.identity = {'version': '1.0.9', 'instanceId': 'a' * 32}

    def dispatch(self, tool, arguments):
        self.assertIsNotNone(importlib.util.find_spec('automation_api'), '缺少工作台自动化接口')
        from automation_api import dispatch
        return dispatch(self.app, tool, arguments, self.identity)

    def test_capabilities_discover_workbench_and_batch_tools(self):
        result = self.dispatch('get_capabilities', {})
        self.assertEqual(result['workbench_version'], '1.0.9')
        self.assertEqual(result['instance_id'], self.identity['instanceId'])
        self.assertEqual(set(result['destinations']), {'local', 'cloud'})
        self.assertIn('plan_batch', result['tools'])
        self.assertIn('read_preview', result['tools'])

    def test_delivery_tools_reject_legacy_nas_mode(self):
        with self.assertRaisesRegex(ValueError, 'cloud'):
            self.dispatch('get_delivery_status', {'export_id': 'legacy', 'mode': 'nas'})

    def test_export_preferences_use_the_same_default_as_desktop(self):
        self.app.preferences['export_destination'] = 'nas'
        self.assertEqual(self.dispatch('get_preferences', {})['workbench']['export_destination'], 'cloud')
        with self.assertRaisesRegex(ValueError, '边套边传.*先套后传'):
            self.dispatch('save_preferences', {'section': 'workbench', 'preferences': {'export_destination': 'nas'}})
        self.dispatch('save_preferences', {'section': 'workbench', 'preferences': {'export_destination': 'local'}})
        self.assertEqual(self.dispatch('get_preferences', {})['workbench']['export_destination'], 'local')

    def test_preview_handles_actual_image_and_rejects_outside_files(self):
        preview = self.root / 'previews' / 'sample.png'
        Image.new('RGBA', (1200, 600), (1, 2, 3, 127)).save(preview)
        result = self.dispatch('read_preview', {'asset': '/media/previews/sample.png'})
        self.assertEqual((result['width'], result['height']), (1000, 500))
        self.assertEqual(result['mimeType'], 'image/png')
        with self.assertRaisesRegex(ValueError, '预览'):
            self.dispatch('read_preview', {'asset': '/media/previews/../template.psd'})

    def test_completed_operation_remains_addressable_after_next_task(self):
        import threading
        gate = threading.Event()
        self.addCleanup(gate.set)
        first = self.app.start('preview', lambda: self.app.update(preview=[{'url': '/media/previews/a.png'}]))
        from time import monotonic, sleep
        deadline = monotonic() + 5
        while self.app.control and monotonic() < deadline:
            sleep(.01)
        self.app.start('preview', lambda: gate.wait(2))
        result = self.dispatch('get_operation', {'operation_id': first['task_id']})
        self.assertEqual(result['status'], 'done')
        self.assertEqual(result['preview'], [{'url': '/media/previews/a.png'}])

    def test_stopped_overview_cannot_return_previous_image(self):
        from time import monotonic, sleep
        self.app.task['overview'] = {'url': '/media/previews/old.jpg'}
        operation = self.app.start('overview', lambda: self.app.control.stop.set())
        deadline = monotonic() + 5
        while self.app.control and monotonic() < deadline:
            sleep(.01)
        result = self.dispatch('get_operation', {'operation_id': operation['task_id']})
        self.assertEqual(result['status'], 'stopped')
        self.assertNotIn('overview', result)

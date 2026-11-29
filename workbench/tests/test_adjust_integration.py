import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.request import Request, urlopen

from PIL import Image
from service import Service
from server import create_server
from artwork_adjust import DEFAULT_SETTINGS
import artwork_adjust
import artwork_adjust_service


class AdjustIntegrationTests(unittest.TestCase):
    def test_stopped_preview_cannot_relabel_previous_result_as_current(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            source = root / 'print.png'
            Image.new('RGBA', (30, 20), 'red').save(source)
            service = Service(root / 'state')
            def finished():
                deadline = time.monotonic() + 5
                while service.task['status'] == 'running' and time.monotonic() < deadline:
                    time.sleep(.01)
                self.assertEqual(service.task['status'], 'done')
            artwork_adjust_service.preview(service, source, {})
            finished()
            self.assertEqual(service.task['adjust_preview']['output_size'], [30, 20])
            process = artwork_adjust.process_image
            def stop_during_processing(image, settings):
                result = process(image, settings)
                service.control.stop.set()
                return result
            with patch.object(artwork_adjust, 'process_image', side_effect=stop_during_processing):
                artwork_adjust_service.preview(service, source, dict(size_mode='width', width=120))
                finished()
            self.assertIsNone(service.task.get('adjust_preview'))
            service.close()

    def test_single_export_folder_can_be_opened_from_completion_button(self):
        with tempfile.TemporaryDirectory() as folder:
            service = Service(Path(folder) / 'state')
            output = Path(folder) / 'exported'
            output.mkdir()
            service.task.update(kind='adjust_export', status='done', results=[str(output)])
            with patch('os.startfile') as opened:
                service.open_output(str(output))
                opened.assert_called_once_with(str(output.resolve()))
            service.close()

    def test_http_adjustment_preview_and_export_need_no_psd(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            source = root / 'print.png'
            image = Image.new('RGBA', (60, 80))
            image.paste((200, 50, 10, 128), (10, 10, 50, 70))
            image.save(source)
            service = Service(root / 'state')
            server = create_server(service)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            def post(route, payload):
                data = json.dumps(payload).encode()
                request = Request(f'http://127.0.0.1:{server.server_port}{route}', data,
                                  {'Content-Type': 'application/json', 'X-Workbench': '1'})
                with urlopen(request, timeout=10) as response:
                    return json.load(response)
            def finished():
                deadline = time.monotonic() + 10
                while service.task['status'] in ('running', 'paused', 'stopping') and time.monotonic() < deadline:
                    time.sleep(.01)
                self.assertEqual(service.task['status'], 'done', service.task)
            try:
                settings = dict(DEFAULT_SETTINGS, size_mode='width', width=2.54, unit='cm', ppi=100)
                post('/api/adjust/preview', dict(source=str(source), settings=settings))
                finished()
                self.assertEqual(service.task['adjust_preview']['output_size'], [100, 150])
                post('/api/adjust/export', dict(source=str(source), output=str(root / 'output'), settings=settings))
                finished()
                with Image.open(service.task['adjust_export']['path']) as exported:
                    self.assertEqual(exported.size, (100, 150))
                    self.assertAlmostEqual(exported.info['dpi'][0], 100, places=1)
                    self.assertEqual(exported.getchannel('A').getextrema(), (128, 128))
                self.assertEqual(service.templates, [])
                self.assertEqual(service.preferences['settings']['ppi'], 72)
            finally:
                server.shutdown()
                server.server_close()
                thread.join(5)
                service.close()

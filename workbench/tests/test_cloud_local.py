import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from cloud_export import CloudExports
import test_export_rules as fixtures


class CloudLocalTests(unittest.TestCase):
    def test_offline_upload_finishes_local_render_and_restart_retries_only_transfer(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _, source, output, settings = fixtures.make_batch(root)
            app = fixtures.ExportRuleTests.batch_service(root)
            with patch.object(app.cloud, '_call', side_effect=ConnectionError('QA offline')):
                ident = app.batch(['a'], source, output, settings, cloud={})['cloudId']
                stop = time.monotonic() + 12
                while app.control is not None or app.cloud.active is not None:
                    self.assertLess(time.monotonic(), stop)
                    time.sleep(.02)
            job = app.cloud.jobs[ident]
            self.assertEqual((job['render'], job['upload'], job['generated']), ('complete', 'failed', 9))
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

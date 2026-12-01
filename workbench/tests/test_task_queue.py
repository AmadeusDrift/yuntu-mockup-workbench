import json
import tempfile
import threading
import time
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

from PIL import Image
import engine
import test_export_rules as fixtures
from service import Service


class QueueTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        _, self.input, self.output, self.settings = fixtures.make_batch(self.root, ('flower.png', 'leaf.png'))
        self.app = fixtures.ExportRuleTests.batch_service(self.root)

    def payload(self, ids, names=(), **extra):
        settings = dict(self.settings)
        if names:
            settings.update(export_scope='selected', selected_artworks=[str(self.input / name) for name in names])
        return dict(request_id=str(uuid.uuid4()), ids=ids, input=str(self.input), output=str(self.output),
                    settings=settings, **extra)

    def add(self, ids, names=(), **extra):
        return self.app.queue.add(self.payload(ids, names, **extra))['id']

    def wait(self):
        deadline = time.monotonic() + 12
        while time.monotonic() < deadline:
            with self.app.lock:
                if not self.app.queue.running and self.app.control is None:
                    return [j['status'] for j in self.app.queue.jobs]
            time.sleep(.01)
        self.fail(str(self.app.task))

    def test_pairs_freeze_scene_source_and_settings_then_advance_in_order(self):
        self.settings.update(output_layout='flat', flat_naming='{template}_{artwork}_{scene}')
        first = self.payload(['a'], ['flower.png'], scene_selection={'a':['2']})
        key = self.app.queue.add(first)['id']
        self.assertEqual(self.app.queue.add(first)['id'], key)
        first['settings']['selected_artworks'].clear()
        first['scene_selection']['a'].clear()
        self.add(['b'], ['leaf.png'], scene_selection={'b':['3']})
        self.app.templates[0]['scenes'][1]['mode'] = 'skip'
        self.assertFalse(list(self.output.iterdir()))
        self.app.queue.command('start')
        self.assertEqual(self.wait(), ['done','done'])
        batches = [Path(h['path']) for h in reversed(self.app.history)]
        self.assertEqual([[p.name for p in b.glob('*.png')] for b in batches],
                         [['Alpha_flower_2.png'], ['Beta_leaf_3.png']])
        self.assertEqual(self.app.preferences['input'], '')
        with Image.open(batches[1] / 'Beta_leaf_3.png') as im:
            self.assertEqual(im.getpixel((12,12)), (255,255,0,255))
        persisted = Service(self.root/'data').queue.summary()
        self.assertEqual([j['status'] for j in persisted['jobs']], ['done','done'])
        self.assertFalse(persisted['running'])
        self.assertTrue(all('plan' not in job for job in persisted['jobs']))

    def test_folder_and_multiple_templates_exclude_newly_added_artwork(self):
        self.settings.update(output_layout='flat', flat_naming='{template}_{artwork}_{scene}')
        self.add(['a','b'], scene_selection={'a':['1'],'b':['2']})
        Image.new('RGB',(20,20),'red').save(self.input/'new.png')
        self.app.queue.command('start')
        self.assertEqual(self.wait(), ['done'])
        self.assertEqual({p.name for p in self.output.rglob('*.png')},
                         {'Alpha_flower_1.png','Alpha_leaf_1.png','Beta_flower_2.png','Beta_leaf_2.png'})

    def test_draft_submission_respects_hold_and_dispatches_in_fifo_order(self):
        gate = threading.Event()
        self.app.start('batch', lambda: gate.wait(6))
        first = self.add(['a'], auto_start=True)
        self.app.queue.command('hold')
        second = self.add(['b'], auto_start=True)
        gate.set()
        self.assertEqual(self.wait(), ['pending', 'pending'])
        self.app.queue.command('start')
        self.assertEqual(self.wait(), ['done', 'done'])
        self.assertEqual([j['id'] for j in self.app.queue.jobs], [first, second])

    def test_bad_input_is_reported_and_next_pair_still_exports(self):
        self.add(['a'], ['flower.png'])
        self.add(['b'], ['leaf.png'])
        (self.input/'flower.png').unlink()
        self.app.queue.command('start')
        self.assertEqual(self.wait(), ['failed','done'])
        jobs = self.app.queue.summary()['jobs']
        self.assertIn('失败',jobs[0]['message'])
        self.assertEqual(len(list(Path(jobs[1]['results'][0]).rglob('*.png'))), 3)

    def test_running_worker_can_accept_more_pairs_and_hold_after_current(self):
        first = self.add(['a'], ['flower.png'])
        entered, release = threading.Event(), threading.Event()
        original = self.app.run_prepared_batch
        def gated(plan):
            entered.set()
            if not release.wait(6): raise TimeoutError()
            original(plan)
        with patch.object(self.app,'run_prepared_batch',gated):
            self.app.queue.command('start')
            self.assertTrue(entered.wait(3))
            second = self.add(['b'], ['leaf.png'])
            third = self.add(['b'], ['flower.png'])
            self.app.queue.command('up', third)
            with self.assertRaises(ValueError): self.app.queue.command('remove', first)
            with self.assertRaises(ValueError): self.app.command('stop', third)
            self.app.queue.command('remove',second)
            self.app.queue.command('hold')
            release.set()
            self.assertEqual(self.wait(), ['done','pending'])
        self.app.queue.command('start')
        self.assertEqual(self.wait(), ['done','done'])
        self.assertEqual([j['id'] for j in self.app.queue.jobs], [first,third])

    def test_queue_waits_for_direct_work_and_duplicate_submissions_are_atomic(self):
        gate = threading.Event()
        self.app.start('preview', lambda: gate.wait(6))
        data = self.payload(['a'], ['flower.png'])
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(self.app.queue.add, [data]*4))
        self.assertEqual(len({r['id'] for r in results}),1)
        self.app.queue.command('start')
        self.assertEqual(self.app.queue.jobs[0]['status'], 'pending')
        gate.set()
        self.assertEqual(self.wait(), ['done'])
        self.assertEqual(len(self.app.history),1)

    def test_saved_multi_template_job_resumes_its_own_outputs_without_duplicates(self):
        first = self.add(['a','b'], ['flower.png'])
        self.add(['b'], ['leaf.png'])
        original = engine.batch
        def stop_after_template(*args, **kwargs):
            result = original(*args, **kwargs)
            self.app.command('stop-all')
            return result
        with patch.object(engine, 'batch', stop_after_template):
            self.app.queue.command('start')
            self.assertEqual(self.wait(), ['stopped','pending'])
        stamps = {p:p.stat().st_mtime_ns for p in self.output.rglob('*.png')}
        self.assertEqual(len(stamps),3)
        self.app = fixtures.ExportRuleTests.batch_service(self.root)
        self.app.queue.command('retry',first)
        self.app.queue.command('up',first)
        self.app.queue.command('start')
        self.assertEqual(self.wait(), ['done','done'])
        self.assertEqual(len(self.app.history),3)
        self.assertEqual(len(list(self.output.rglob('*.png'))),9)
        self.assertTrue(all(p.stat().st_mtime_ns==stamp for p,stamp in stamps.items()))

    def test_unclean_restart_preserves_order_and_requires_explicit_start(self):
        first = self.add(['a'], ['flower.png'])
        second = self.add(['b'], ['leaf.png'])
        queue_file = self.app.root / self.app.queue.filename
        saved = json.loads(queue_file.read_text(encoding='utf-8'))
        saved[0]['status'] = 'running'
        self.app.save(self.app.queue.filename,saved)
        self.app = fixtures.ExportRuleTests.batch_service(self.root)
        self.assertEqual(self.wait(), ['interrupted','pending'])
        self.assertEqual([j['id'] for j in self.app.queue.jobs],[first,second])
        self.assertFalse(list(self.output.iterdir()))

    def test_shutdown_prevents_dispatch_while_the_window_is_closing(self):
        self.add(['a'], ['flower.png'])
        self.app.command('shutdown')
        with self.assertRaisesRegex(ValueError, '正在关闭'): self.app.queue.command('start')
        with self.assertRaisesRegex(ValueError, '正在关闭'): self.add(['b'], ['leaf.png'])
        self.assertEqual(self.wait(), ['pending'])

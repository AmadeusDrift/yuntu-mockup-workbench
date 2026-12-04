import json
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from PIL import Image

import catalog
from service import Service


class BatchContractTests(unittest.TestCase):
    def setUp(self):
        from batch_contract import get_batch, plan_batch, submit_batch

        self.plan_batch = plan_batch
        self.submit_batch = submit_batch
        self.get_batch = get_batch
        area = Path(__file__).resolve().parents[2] / '.analysis-temp'
        area.mkdir(exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=area)
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.service = Service(self.root / 'data')
        self.service.manifest = lambda template: self.compiled_for(template)
        self.document = {'templates': [], 'artworks': [],
                         'export': {'mode': 'local', 'output': 'finished', 'format': 'png'}}
        self.add_template('shirt', [('details', 4), ('hero', 1)])
        self.add_template('frame', [('hero', 1)])
        self.add_artwork('first', 'shirt', 'variant-01', 'red')
        self.add_artwork('second', 'frame', 'variant-02', 'blue')
        self.manifest = self.root / 'batch.json'

    def add_template(self, template_id, mappings):
        path = self.root / f'{template_id}.psd'
        path.write_bytes(template_id.encode())
        signature = catalog.fingerprint(path)
        scene_ids = dict.fromkeys(sorted(scene for scene, _ in mappings))
        scenes = [dict(id=scene, name=scene, mode='replace', targets=['print'],
                       candidates=[dict(id='print')]) for scene in scene_ids]
        self.service.templates.append(dict(id=template_id, name=template_id, path=str(path),
                                           digest=signature['sha256'], signature=signature, scenes=scenes))
        self.document['templates'].append(dict(template_id=template_id, sha256=signature['sha256'], scenes=[
            dict(scene_id=scene, slot=slot) for scene, slot in mappings]))

    def add_artwork(self, folder, template, sku, color):
        path = self.root / folder / 'same.png'
        path.parent.mkdir()
        Image.new('RGB', (20, 20), color).save(path)
        self.document['artworks'].append(dict(path=f'{folder}/same.png', template_id=template,
                                               sku=sku, sha256=catalog.fingerprint(path)['sha256']))
        return path

    def compiled_for(self, template):
        path = self.service.cache.root / (template['id'] * 64)[:64] / 'template.json'
        path.parent.mkdir(exist_ok=True)
        Image.new('RGBA', (20, 20), 'gray').save(path.parent / 'lid.png')
        pages = []
        for scene in template['scenes']:
            if scene['mode'] == 'skip':
                continue
            slot = dict(kind='slot', native_size=[20, 20], quad=[[0, 0], [20, 0], [20, 20], [0, 20]], opacity=255)
            print_op = (dict(kind='clipstack', base_op=slot, ops=[], blend='multiply')
                        if scene['id'] == 'details' else dict(slot, blend='multiply'))
            pages.append(dict(name=scene['id'], width=20, height=20, slots=1,
                              ops=[dict(kind='static', asset='lid.png'), print_op]))
        path.write_text(json.dumps(dict(version=4, workbench=True, scenes=pages)), encoding='utf-8')
        return path

    def plan(self):
        self.manifest.write_text(json.dumps(self.document), encoding='utf-8')
        return self.plan_batch(self.service, self.manifest)

    def wait(self, batch_id):
        until = time.monotonic() + 12
        while time.monotonic() < until:
            value = self.get_batch(self.service, batch_id)
            if value['status'] in ('done', 'partial', 'failed'):
                return value
            time.sleep(.05)
        self.fail(f'batch is still {value}')

    def test_disjoint_templates_and_explicit_slots_run_through_queue(self):
        plan = self.plan()
        self.assertEqual((plan['set_count'], plan['image_count']), (2, 3))
        self.assertFalse((self.root / 'finished').exists())
        submitted = self.submit_batch(self.service, plan['plan_id'], 'same-request')
        result = self.wait(submitted['batch_id'])
        self.assertEqual(result['status'], 'done', result)
        self.assertEqual(result['complete_count'], 3)
        rows = result['results']
        self.assertEqual({(row['sku'], row['scene_id'], row['slot']) for row in rows},
                         {('variant-01', 'hero', 1), ('variant-01', 'details', 4), ('variant-02', 'hero', 1)})
        for row in rows:
            path = Path(row['local_path'])
            self.assertEqual(path.name, f"{row['sku']}_{row['slot']:02d}.png")
            self.assertEqual(row['sha256'], catalog.fingerprint(path)['sha256'])
            with Image.open(path) as image:
                self.assertEqual(image.getpixel((10, 10))[:3], (255, 0, 0) if row['sku'].endswith('01') else (0, 0, 255))
        page = self.get_batch(self.service, submitted['batch_id'], offset=1, limit=1)
        self.assertEqual(page['results'], rows[1:2])
        self.assertEqual(json.loads(Path(page['manifest_path']).read_text(encoding='utf-8'))['results'], rows)

    def test_repeated_request_is_durable_and_conflicts_with_another_plan(self):
        plan = self.plan()
        self.service.queue.command('hold')
        with ThreadPoolExecutor(max_workers=4) as pool:
            submissions = list(pool.map(lambda _: self.submit_batch(self.service, plan['plan_id'], 'repeat'), range(8)))
        batch_id = submissions[0]['batch_id']
        self.assertEqual({row['batch_id'] for row in submissions}, {batch_id})
        self.assertEqual(len(self.service.queue.jobs), 1)
        restarted = Service(self.service.root)
        self.assertEqual(self.submit_batch(restarted, plan['plan_id'], 'repeat')['batch_id'], batch_id)
        self.document['export']['output'] = 'different'
        changed = self.plan()
        with self.assertRaisesRegex(ValueError, 'request_id'):
            self.submit_batch(self.service, changed['plan_id'], 'repeat')

    def test_rechecks_artwork_sha_when_size_and_timestamp_are_the_same(self):
        plan = self.plan()
        path = self.root / 'first' / 'same.png'
        stat = path.stat()
        original = path.read_bytes()
        path.write_bytes(original[:-1] + bytes([original[-1] ^ 1]))
        os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        with self.assertRaisesRegex(ValueError, r'first[\\/]same\.png'):
            self.submit_batch(self.service, plan['plan_id'], 'changed-artwork')
        self.assertEqual(self.service.queue.jobs, [])

    def test_queued_render_rechecks_psd_before_any_output(self):
        plan = self.plan()
        self.service.queue.command('hold')
        submitted = self.submit_batch(self.service, plan['plan_id'], 'changed-psd')
        (self.root / 'frame.psd').write_bytes(b'other')
        self.service.queue.command('start')
        result = self.wait(submitted['batch_id'])
        self.assertEqual(result['status'], 'failed')
        self.assertIn('frame.psd', result['message'])
        self.assertFalse((self.root / 'finished').exists())

    def test_poll_during_failure_keeps_status_and_reason_together(self):
        import batch_contract

        plan = self.plan()
        self.service.queue.command('hold')
        batch_id = self.submit_batch(self.service, plan['plan_id'], 'failure-during-poll')['batch_id']
        (self.root / 'frame.psd').write_bytes(b'changed')
        release = threading.Event()
        execute = self.service.run_prepared_batch
        read_plan = batch_contract._stored_plan

        def wait_for_poll(prepared):
            if not release.wait(10):
                raise RuntimeError('poll did not arrive')
            return execute(prepared)

        def finish_during_poll(service, plan_id):
            release.set()
            deadline = time.monotonic() + 10
            while self.get_batch(service, batch_id, summary_only=True)['status'] != 'failed':
                self.assertLess(time.monotonic(), deadline)
                time.sleep(.01)
            return read_plan(service, plan_id)

        with patch.object(self.service, 'run_prepared_batch', side_effect=wait_for_poll):
            try:
                self.service.queue.command('start')
                with patch.object(batch_contract, '_stored_plan', side_effect=finish_during_poll):
                    overlapping = self.get_batch(self.service, batch_id)
            finally:
                release.set()
        if overlapping['status'] == 'failed':
            self.assertIn('frame.psd', overlapping['message'])
        terminal = self.get_batch(self.service, batch_id)
        self.assertEqual(terminal['status'], 'failed')
        self.assertIn('frame.psd', terminal['message'])
        self.assertEqual(terminal['failed_count'], terminal['image_count'])

    def test_public_batch_preflight_rejects_legacy_nas(self):
        self.document['export'].update(mode='nas', format='jpg', operatorId='tester')
        with self.assertRaisesRegex(ValueError, '边套边传.*先套后传|先套后传.*边套边传'):
            self.plan()

    def test_unsubmitted_legacy_nas_plan_cannot_start_new_batch(self):
        plan = self.plan()
        saved = self.service.root / 'automation-plans' / f"{plan['plan_id']}.json"
        legacy = json.loads(saved.read_text(encoding='utf-8'))
        legacy['explicit']['mode'] = 'nas'
        saved.write_text(json.dumps(legacy), encoding='utf-8')
        with self.assertRaisesRegex(ValueError, '边套边传.*先套后传|先套后传.*边套边传'):
            self.submit_batch(self.service, plan['plan_id'], 'legacy-not-yet-submitted')
        self.assertFalse(self.service.queue.jobs)

    def test_cloud_requires_slot_one_for_each_sku(self):
        self.document['export'].update(mode='cloud', format='jpg')
        self.document['templates'][1]['scenes'][0]['slot'] = 7
        with self.assertRaisesRegex(ValueError, r'variant-02.*主图'):
            self.plan()

    def test_pausing_pending_batch_leaves_other_work_dispatchable(self):
        from batch_contract import control_batch

        plan = self.plan()
        self.service.queue.command('hold')
        paused = self.submit_batch(self.service, plan['plan_id'], 'pause-me')['batch_id']
        waiting = self.submit_batch(self.service, plan['plan_id'], 'leave-queued')['batch_id']
        control_batch(self.service, paused, 'pause')
        self.assertEqual(self.get_batch(self.service, paused)['status'], 'paused')
        self.service.queue.command('start')
        self.assertEqual(self.wait(waiting)['status'], 'done')
        self.assertEqual(self.get_batch(self.service, paused)['status'], 'paused')
        control_batch(self.service, paused, 'continue')
        self.assertEqual(self.wait(paused)['status'], 'done')

    def test_summary_poll_does_not_read_plans_or_product_results(self):
        plan = self.plan()
        submitted = self.submit_batch(self.service, plan['plan_id'], 'summary-only')
        self.wait(submitted['batch_id'])
        with patch('batch_contract._read', side_effect=AssertionError('summary should not read result or plan files')):
            summary = self.get_batch(self.service, submitted['batch_id'], summary_only=True)
        self.assertEqual(summary['status'], 'done')
        self.assertEqual((summary['set_count'], summary['image_count'], summary['complete_count']), (2, 3, 3))
        self.assertEqual(summary['results'], [])

    def test_slow_partial_poll_cannot_replace_completed_manifest(self):
        import batch_contract

        plan = self.plan()
        self.service.queue.command('hold')
        batch_id = self.submit_batch(self.service, plan['plan_id'], 'publish-once')['batch_id']
        entered, release = threading.Event(), threading.Event()
        read_plan = batch_contract._stored_plan
        main_thread = threading.get_ident()

        def delay_partial(service, plan_id):
            if threading.get_ident() != main_thread:
                entered.set()
                self.assertTrue(release.wait(10))
            return read_plan(service, plan_id)

        with ThreadPoolExecutor(max_workers=1) as pool, patch.object(batch_contract, '_stored_plan', side_effect=delay_partial):
            pending = pool.submit(self.get_batch, self.service, batch_id)
            try:
                self.assertTrue(entered.wait(5))
                self.service.queue.command('start')
                deadline = time.monotonic() + 10
                while (summary := self.get_batch(self.service, batch_id, summary_only=True))['status'] != 'done':
                    self.assertLess(time.monotonic(), deadline)
                    time.sleep(.025)
                complete = self.get_batch(self.service, batch_id)
                target = Path(complete['manifest_path'])
                original = target.read_bytes()
                modified = target.stat().st_mtime_ns
            finally:
                release.set()
            partial = pending.result(timeout=10)
        self.assertEqual(target.read_bytes(), original)
        self.assertTrue(summary['ready_to_fill'])
        self.assertTrue(summary['manifest_requires_detail'])
        self.assertIsNone(summary['manifest_path'])
        self.assertIsNone(partial['manifest_path'])
        self.get_batch(self.service, batch_id)
        self.assertEqual(target.stat().st_mtime_ns, modified)
        summary = self.get_batch(self.service, batch_id, summary_only=True)
        self.assertFalse(summary['manifest_requires_detail'])
        self.assertEqual(summary['manifest_path'], str(target))

    def test_targeted_start_respects_explicit_hold_and_fifo_head(self):
        from batch_contract import control_batch

        plan = self.plan()
        self.service.queue.command('hold')
        first = self.submit_batch(self.service, plan['plan_id'], 'fifo-head')['batch_id']
        later = self.submit_batch(self.service, plan['plan_id'], 'fifo-tail')['batch_id']
        paused = control_batch(self.service, later, 'start')
        self.assertEqual((paused['status'], paused['blocked_by']), ('pending', 'queue_held'))
        self.assertTrue(self.service.queue.held)
        self.assertFalse(self.service.queue.running)
        restarted = Service(self.service.root)
        self.assertFalse(restarted.queue.held)
        for action in ('start', 'continue', 'retry'):
            queued = control_batch(restarted, later, action)
            self.assertEqual((queued['status'], queued['blocked_by']), ('pending', 'fifo'))
            self.assertFalse(restarted.queue.running)
        self.assertEqual([(job['id'], job['status']) for job in restarted.queue.jobs], [(first, 'pending'), (later, 'pending')])

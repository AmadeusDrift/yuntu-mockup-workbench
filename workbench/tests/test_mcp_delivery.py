import hashlib
import json
from pathlib import Path
import sqlite3
import time
import unittest
import uuid
from unittest.mock import patch
from xml.etree import ElementTree
from zipfile import ZipFile

from batch_contract import control_batch
import test_mcp_batch_contract


class BatchDeliveryTests(unittest.TestCase):
    setUp = test_mcp_batch_contract.BatchContractTests.setUp
    add_template = test_mcp_batch_contract.BatchContractTests.add_template
    add_artwork = test_mcp_batch_contract.BatchContractTests.add_artwork
    compiled_for = test_mcp_batch_contract.BatchContractTests.compiled_for
    plan = test_mcp_batch_contract.BatchContractTests.plan

    def until(self, predicate):
        deadline = time.monotonic() + 12
        while time.monotonic() < deadline:
            value = predicate()
            if value:
                return value
            time.sleep(.025)
        self.fail(f'Timed out. Queue={self.service.queue.summary()} task={self.service.task}')

    def test_local_retry_restores_only_failed_products(self):
        import parallel_batch

        plan = self.plan()
        real_render = parallel_batch.prepare_product

        def corrupt_second(renderer, source, *args, **kwargs):
            if source.parent.name == 'second':
                raise PermissionError('injected render failure')
            return real_render(renderer, source, *args, **kwargs)

        with patch.object(parallel_batch, 'prepare_product', side_effect=corrupt_second):
            batch = self.submit_batch(self.service, plan['plan_id'], 'local-retry')['batch_id']
            self.until(lambda: self.service.queue.jobs[-1]['status'] == 'partial')
        partial = self.get_batch(self.service, batch)
        self.assertEqual((partial['complete_count'], partial['failed_count']), (2, 1))
        failed = [row for row in partial['results'] if row['error']]
        self.assertEqual(failed[0]['sku'], 'variant-02')
        path = Path(partial['results'][0]['local_path'])
        before = path.stat().st_mtime_ns
        control_batch(self.service, batch, 'retry')
        self.until(lambda: self.service.queue.jobs[-1]['status'] == 'done')
        done = self.get_batch(self.service, batch)
        self.assertEqual((done['complete_count'], done['failed_count']), (3, 0))
        self.assertEqual(path.stat().st_mtime_ns, before)

    def test_cloud_retry_reuses_local_products_and_sku_slot_workbook(self):
        self.add_artwork('third', 'frame', 'variant-03', 'green')
        self.document['export'].update(mode='cloud', format='jpg')
        plan = self.plan()
        cloud = self.service.cloud
        with patch.object(cloud, 'retry_delays', ()), patch.object(cloud, 'session', side_effect=ConnectionError('test offline')):
            batch = self.submit_batch(self.service, plan['plan_id'], 'cloud-retry')['batch_id']
            cloud_id = self.service.queue.jobs[-1]['cloudId']
            self.until(lambda: self.service.queue.jobs[-1]['status'] == 'done' and cloud.active is None)
        offline = self.get_batch(self.service, batch)
        self.assertEqual((offline['status'], offline['upload'], offline['rendered_count']), ('delivery_stopped', 'failed', 4))
        self.assertEqual(cloud.jobs[cloud_id]['groupImageCounts'], [2, 2])
        self.assertEqual(cloud.jobs[cloud_id]['groupSetCounts'], [1, 2])
        folder = cloud.root / cloud_id
        sealed = json.loads((folder / 'items.json').read_bytes())
        receipt = [dict(number=i, file=item['file'], sha256=item['sha256'], fileId=f'confirmed-{i}',
                        url=cloud.api + f'/img/confirmed-{i}') for i, item in enumerate(sealed, 1)]
        saved_batch = json.loads((folder / 'plan.json').read_bytes())['cloud']
        with sqlite3.connect(folder / 'cloud.sqlite3') as checkpoint:
            checkpoint.execute('CREATE TABLE checkpoint(owner TEXT, meta TEXT)')
            checkpoint.execute('CREATE TABLE checkpoint_item(owner TEXT, itemId TEXT, data TEXT)')
            owner = saved_batch['owner']
            meta = dict(ownerId=owner, clientTaskId=saved_batch['batchId'], groupId=saved_batch['groupId'])
            checkpoint.execute('INSERT INTO checkpoint VALUES (?,?)', (owner, json.dumps(meta)))
            for number, digest in [('1', sealed[0]['sha256']), ('2', '0' * 64)]:
                row = receipt[int(number) - 1]
                item = dict(id=number, status='success', relativePath=row['file'], sha256=digest,
                            fileId=row['fileId'], url=row['url'])
                checkpoint.execute('INSERT INTO checkpoint_item VALUES (?,?,?)', (owner, number, json.dumps(item)))
        checkpoint.close()
        partial = self.get_batch(self.service, batch)
        self.assertEqual(partial['complete_count'], 1)
        self.assertEqual(partial['results'][0]['url'], receipt[0]['url'])
        self.assertIsNone(partial['results'][1]['url'])
        (folder / 'urls.json').write_text(json.dumps(dict(exportId=cloud_id, rows=receipt)), encoding='utf-8')
        with patch.object(self.service, 'start', side_effect=AssertionError('must not re-render on upload retry')):
            control_batch(self.service, batch, 'retry')
            self.until(lambda: cloud.jobs[cloud_id]['upload'] == 'ready')
        done = self.get_batch(self.service, batch)
        self.assertTrue(done['ready_to_fill'])
        self.assertEqual(done['complete_count'], 4)
        self.assertEqual([row['sha256'] for row in offline['results']], [row['sha256'] for row in done['results']])
        for row, uploaded in zip(done['results'], receipt):
            self.assertEqual((row['relative_path'], row['url']), (uploaded['file'], uploaded['url']))
        with ZipFile(done['workbook_path']) as workbook:
            sheet = workbook.read('xl/worksheets/sheet1.xml').decode()
        cells = {cell.get('r'): ''.join(cell.itertext()) for cell in ElementTree.fromstring(sheet).findall('.//{*}c')}
        self.assertEqual(cells['A2'], 'variant-01')
        self.assertEqual(cells['B2'], receipt[1]['url'])
        self.assertEqual(cells['E2'], receipt[0]['url'])
        self.assertNotIn('C2', cells)
        slot_rows = {(row['sku'], row['slot']) for row in done['results']}
        self.assertEqual(slot_rows, {('variant-01', 1), ('variant-01', 4), ('variant-02', 1), ('variant-03', 1)})

    def test_legacy_nas_queue_can_read_business_sku_and_sparse_slots(self):
        import nas_export

        share = self.root / 'nas-share'
        for folder in ('incoming/成品/tester', 'incoming/导出请求', 'results/按请求'):
            (share / folder).mkdir(parents=True)
        self.service.nas.share = share
        self.addCleanup(self.service.nas.shutdown)
        self.document['export']['format'] = 'jpg'
        plan = self.plan()
        saved = self.service.root / 'automation-plans' / (plan['plan_id'] + '.json')
        legacy = json.loads(saved.read_text(encoding='utf-8'))
        batch = str(uuid.uuid4())
        legacy['explicit'].update(mode='nas', batch_id=batch)
        legacy['output'] = str(self.service.nas.root)
        files = [(Path(file), size, stamp) for file, size, stamp in legacy['files']]
        legacy['nas'] = nas_export.prepare({'operatorId': 'tester', 'product': '测试'}, share, legacy, files)
        saved.write_text(json.dumps(legacy), encoding='utf-8')
        self.service.queue.add_prepared(legacy, batch, auto_start=True,
                                        contract={'plan_id': plan['plan_id'], 'request_id': 'legacy-fixture'})
        export = self.service.queue.jobs[-1]['exportId']
        request = share / 'incoming' / '导出请求' / 'tester' / f'{export}.json'
        self.until(request.is_file)
        original = request.read_bytes()
        receipt = json.loads(original)
        workbook = b'NAS workbook fixture'
        receipt.update(status='ready', manifestSha256=hashlib.sha256(original).hexdigest(),
                       workbook=dict(file=f'urls-{export}.xlsx', sha256=hashlib.sha256(workbook).hexdigest()))
        for index, item in enumerate(receipt['items'], 1):
            item['url'] = f'https://images.htcerp.app/asset/v2/{index:032x}.jpg'
        folder = share / 'results' / '按请求' / 'tester' / export
        folder.mkdir(parents=True)
        (folder / receipt['workbook']['file']).write_bytes(workbook)
        (folder / 'urls.json').write_text(json.dumps(receipt), encoding='utf-8')
        self.until(lambda: self.service.queue.jobs[-1]['status'] == 'done' and self.service.nas.status(export)['status'] == 'ready')
        done = self.get_batch(self.service, batch)
        self.assertTrue(done['ready_to_fill'])
        self.assertEqual(done['workbook_path'], str(folder / receipt['workbook']['file']))
        self.assertEqual(done['complete_count'], 3)
        for result, item in zip(done['results'], receipt['items']):
            self.assertEqual((result['sku'], result['slot'], result['sha256'], result['url']),
                             (item['sku'], item['slot'], item['sha256'], item['url']))
            self.assertTrue(Path(result['nas_path']).is_file())

    def test_cloud_can_retry_after_registration_is_interrupted(self):
        import engine

        self.document['export'].update(mode='cloud', format='jpg')
        plan = self.plan()
        write = engine.write_json

        def fail_status(path, data):
            if Path(path).name == 'status.json':
                raise OSError('interrupted before status commit')
            return write(path, data)

        with patch.object(engine, 'write_json', side_effect=fail_status):
            batch = self.submit_batch(self.service, plan['plan_id'], 'cloud-register-retry')['batch_id']
            self.until(lambda: self.service.queue.jobs[-1]['status'] == 'failed')
        ident = self.service.queue.jobs[-1]['cloudId']
        cloud = self.service.cloud
        cloud.jobs.clear()  # Simulates reload before a status file was ever committed.
        with patch.object(cloud, 'session', side_effect=ValueError('test remains offline')):
            control_batch(self.service, batch, 'retry')
            self.until(lambda: self.service.queue.jobs[-1]['status'] in ('done', 'failed') and cloud.active is None)
        self.assertEqual(self.service.queue.jobs[-1]['status'], 'done')
        self.assertEqual(self.service.queue.jobs[-1]['cloudId'], ident)
        self.assertEqual(self.get_batch(self.service, batch)['rendered_count'], 3)

    def test_cloud_delivery_supports_new_direct_and_mixed_urls_across_checkpoint_workbook_and_manifest(self):
        self.add_artwork('third', 'frame', 'variant-03', 'green')
        self.document['export'].update(mode='cloud', format='jpg')
        plan = self.plan()
        cloud = self.service.cloud
        img_origin = 'https://img.htcerp.app'
        with patch.object(cloud, 'retry_delays', ()), patch.object(cloud, 'session', side_effect=ConnectionError('test offline')):
            batch = self.submit_batch(self.service, plan['plan_id'], 'cloud-dual-track-delivery')['batch_id']
            cloud_id = self.service.queue.jobs[-1]['cloudId']
            self.until(lambda: self.service.queue.jobs[-1]['status'] == 'done' and cloud.active is None)
        folder = cloud.root / cloud_id
        sealed = json.loads((folder / 'items.json').read_bytes())
        saved_batch = json.loads((folder / 'plan.json').read_bytes())['cloud']
        receipt = [
            dict(
                number=i,
                file=item['file'],
                sha256=item['sha256'],
                fileId=f'dual-{i}',
                url=(f'{cloud.api}/img/dual-{i}' if i == 2 else f'{img_origin}/dual-{i}.jpg'),
            )
            for i, item in enumerate(sealed, 1)
        ]
        with sqlite3.connect(folder / 'cloud.sqlite3') as checkpoint:
            checkpoint.execute('CREATE TABLE checkpoint(owner TEXT, meta TEXT)')
            checkpoint.execute('CREATE TABLE checkpoint_item(owner TEXT, itemId TEXT, data TEXT)')
            owner = saved_batch['owner']
            meta = dict(ownerId=owner, clientTaskId=saved_batch['batchId'], groupId=saved_batch['groupId'])
            checkpoint.execute('INSERT INTO checkpoint VALUES (?,?)', (owner, json.dumps(meta)))
            checkpoint_rows = [
                ('1', sealed[0]['file'], sealed[0]['sha256'], 'dual-1', f'{img_origin}/dual-1.jpg'),
                ('2', sealed[1]['file'], sealed[1]['sha256'], 'dual-2', f'{cloud.api}/img/dual-2'),
                ('3', sealed[2]['file'], sealed[2]['sha256'], 'dual-3', 'https://evil.example/dual-3.jpg'),
                ('4', sealed[3]['file'], sealed[3]['sha256'], 'dual-4', f'{img_origin}/dual-4.gif'),
            ]
            for number, rel, digest, fid, url in checkpoint_rows:
                item = dict(id=number, status='success', relativePath=rel, sha256=digest, fileId=fid, url=url)
                checkpoint.execute('INSERT INTO checkpoint_item VALUES (?,?,?)', (owner, number, json.dumps(item)))
        checkpoint.close()

        partial = self.get_batch(self.service, batch)
        self.assertEqual(partial['complete_count'], 2)
        self.assertEqual(partial['results'][0]['url'], f'{img_origin}/dual-1.jpg')
        self.assertEqual(partial['results'][1]['url'], f'{cloud.api}/img/dual-2')
        self.assertIsNone(partial['results'][2]['url'])
        self.assertIsNone(partial['results'][3]['url'])

        (folder / 'urls.json').write_text(json.dumps(dict(exportId=cloud_id, rows=receipt)), encoding='utf-8')
        with patch.object(self.service, 'start', side_effect=AssertionError('must not re-render on upload retry')):
            control_batch(self.service, batch, 'retry')
            self.until(lambda: cloud.jobs[cloud_id]['upload'] == 'ready')

        done = self.get_batch(self.service, batch)
        self.assertTrue(done['ready_to_fill'])
        self.assertEqual(done['complete_count'], 4)
        self.assertTrue(done['manifest_path'] and Path(done['manifest_path']).is_file())
        manifest = json.loads(Path(done['manifest_path']).read_text(encoding='utf-8'))
        for row, manifest_row, uploaded in zip(done['results'], manifest['results'], receipt):
            self.assertEqual(row['url'], uploaded['url'])
            self.assertEqual(manifest_row['url'], uploaded['url'])

        with ZipFile(done['workbook_path']) as workbook:
            sheet = workbook.read('xl/worksheets/sheet1.xml').decode('utf-8')
        cells = {cell.get('r'): ''.join(cell.itertext()) for cell in ElementTree.fromstring(sheet).findall('.//{*}c')}
        self.assertEqual(cells['A2'], 'variant-01')
        self.assertEqual(cells['B2'], receipt[1]['url'])
        self.assertEqual(cells['E2'], receipt[0]['url'])
        self.assertIn(receipt[2]['url'], cells.values())
        self.assertIn(receipt[3]['url'], cells.values())

"""One append-only render ledger and one native Yuntu upload task per export."""
import hashlib
import json
import os
import re
import secrets
import shutil
import subprocess
import threading
import time
import uuid
from pathlib import Path
from urllib import error, request
from urllib.parse import urlsplit

import engine
import nas_export
import nas_group
import nas_protocol
from nas_spool import Ledger

RUNTIME = Path(__file__).resolve().parent / 'cloud-runtime'
PSD_OPERATOR = 'mockup-psd'
PSD_GROUP = 'mockup-carousel'


def read_json(path):
    return json.loads(path.read_text(encoding='utf-8'))


def assemble(folder, batch, origin, destination=None):
    items = read_json(folder / 'items.json')
    nas_export.check_inventory(batch['rows'], items)
    receipt = read_json(folder / 'urls.json')
    rows = receipt['rows']
    if receipt['exportId'] != batch['exportId'] or len(rows) != len(items):
        raise ValueError('云图回执与本次导出不符')
    links, ids = {}, set()
    for row in rows:
        number, fid = row['number'], row['fileId']
        if type(number) is not int or not 1 <= number <= len(items) or number in links:
            raise ValueError('云图回执图位无效或重复')
        item = items[number - 1]
        if (row['file'] != item['file'] or row['sha256'] != item['sha256'] or fid in ids
                or not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', fid)
                or row['url'] != origin.rstrip('/') + '/img/' + fid):
            raise ValueError('云图链接与本批成品记录不符')
        ids.add(fid)
        links[number] = row['url']
    raw = json.dumps(dict(exportId=batch['exportId'], items=items), ensure_ascii=False).encode()
    table = [item | {'url': links[index]} for index, item in enumerate(items, 1)]
    workbook = nas_group.workbook_bytes(batch, table, 1, hashlib.sha256(raw).hexdigest(), cloud=True)
    if destination is not None:
        if not destination.parent.is_dir() or destination.resolve() != destination:
            raise ValueError('本批保存目录已移动，请恢复原位置后继续')
        nas_protocol.publish(destination, hashlib.sha256(workbook).hexdigest(), lambda out: out.write(workbook), lambda: None)
    else:
        temp = folder / 'links.tmp'
        temp.write_bytes(workbook)
        temp.replace(folder / '产品图片链接.xlsx')
    return raw


class CloudExports:
    def __init__(self, service):
        self.service = service
        self.root = service.root / 'cloud-exports'
        self.root.mkdir(exist_ok=True)
        self.api = read_json(RUNTIME / 'server.json')['apiBase'].rstrip('/')
        if urlsplit(self.api).scheme != 'https':
            raise ValueError('云图服务地址无效')
        self.jobs = {}
        self.waiting = []
        self.active = self.process = None
        self.sessions = {}
        self.auth_lock = threading.Lock()
        self.closed = False
        self.checked_service = None
        self.device = service._read('cloud-device.json', '') or str(uuid.uuid4())
        service.save('cloud-device.json', self.device)
        for path in self.root.glob('*/status.json'):
            job = read_json(path)
            if job['exportId'] != path.parent.name or not re.fullmatch('[a-f0-9]{32}', path.parent.name):
                continue
            if job['render'] == 'running':
                job['render'] = 'complete' if (path.parent / 'items.json').exists() else 'interrupted'
            if job['upload'] in ('running', 'waiting') and job['render'] != 'queued':
                job['upload'] = 'interrupted'
            self.jobs[path.parent.name] = job

    def _call(self, endpoint, payload=None):
        body = json.dumps(payload).encode() if payload is not None else None
        req = request.Request(self.api + '/api/' + endpoint, data=body,
                              headers={'Content-Type': 'application/json', 'X-Device-Id': self.device,
                                       'User-Agent': 'Yuntu-Mockup-Workbench'})
        try:
            with request.urlopen(req, timeout=15) as response:
                return json.load(response)
        except error.HTTPError as exc:
            try:
                detail = json.load(exc)['error']
            except (KeyError, ValueError):
                detail = str(exc.code)
            raise ValueError('云图服务：' + str(detail)) from exc

    def require_service(self):
        if self.checked_service is None or time.monotonic()-self.checked_service > 300:
            if self._call('health').get('mockupUpload') is not True:
                raise ValueError('当前云图服务尚未启用套图接入')
            self.checked_service = time.monotonic()

    def operators(self):
        self.require_service()
        return self._call('operator-status')

    def session(self, operator):
        if not isinstance(operator, str) or not operator or len(operator) > 80:
            raise ValueError('请选择云图运营')
        with self.auth_lock:
            entry = self.sessions.get(operator)
            if not entry or time.monotonic() - entry[0] > 20 * 3600:
                payload = {'username': operator, 'deviceId': self.device}
                if operator == PSD_OPERATOR:
                    proof = self.service._read('cloud-device-proof.json', '')
                    if not proof:
                        proof = secrets.token_hex(32)
                        self.service.save('cloud-device-proof.json', proof)
                    payload['deviceProof'] = proof
                data = self._call('mockup-entry' if operator == PSD_OPERATOR else 'operator-entry', payload)
                entry = (time.monotonic(), data)
                self.sessions[operator] = entry
            return entry[1]

    def groups(self, operator):
        self.require_service()
        return [dict(id=g['id'], name=g['name']) for g in self.session(operator)['groups']
                if g['status'] == 'active' and g['permissions']['upload']]

    def prepare(self, value, plan, files, *, persistent=False):
        if persistent:
            operator = owner = PSD_OPERATOR
            group = dict(id=PSD_GROUP, name='PSD 套图')
        else:
            operator = value['operatorId']
            group = next((g for g in self.groups(operator) if g['id'] == value.get('groupId')), None)
            if not group:
                raise ValueError('请选择有上传权限的云图业务账号')
            owner = self.session(operator)['user']['id']
        product = str(value.get('product', '')).strip() or '、'.join(Path(t.get('path') or t['name']).stem for t in plan['templates'])
        if not 1 <= len(product) <= 150:
            raise ValueError('产品名称须为 1 至 150 个字符')
        rows = nas_export.product_rows(plan, files, cloud=True, local_layout=persistent)
        if not rows:
            raise ValueError('本批没有可导出的图片')
        return dict(exportId=uuid.uuid4().hex, batchId=str(uuid.uuid4()), owner=owner,
                    operatorId=operator, groupId=group['id'], groupLabel=group['name'], product=product,
                    archiveDate=nas_export.admission_date(), rows=rows,
                    **({'localOutput': plan['output']} if persistent else {}))

    def register(self, plan, queue_id=None):
        batch = plan['cloud']
        ident = batch['exportId']
        with self.service.lock:
            if ident in self.jobs:
                return
            folder = self.root / ident
            folder.mkdir(exist_ok=False)
            engine.write_json(folder / 'plan.json', plan)
            slots = [len(selected) for _, selected in plan['scene_numbers']]
            upload_plan = {k:v for k,v in batch.items() if k != 'rows'}
            upload_plan.update(slots=slots, artworks=len(plan['files']), imageCount=len(batch['rows']))
            engine.write_json(folder / 'upload-plan.json', upload_plan)
            job = {k: batch[k] for k in ('exportId','operatorId','groupLabel','product','archiveDate')}
            if 'localOutput' in batch:
                job['output'] = batch['localOutput']
            job.update(queueId=queue_id, imageCount=len(batch['rows']), templates=[t['name'] for t in plan['templates']],
                       generated=0, confirmed=0, setCount=len(slots)*len(plan['files']), completeSets=0, partialSets=0, render='queued', upload='waiting', created=time.time(), message='')
            self.jobs[ident] = job
            self.update(ident, **job)

    def update(self, ident, **changes):
        with self.service.lock:
            job = self.jobs[ident]
            job.update(changes)
            engine.write_json(self.root / ident / 'status.json', job)

    def run(self, plan):
        batch = plan['cloud']
        ident = batch['exportId']
        self.register(plan, self.service.task.get('queue_id'))
        folder = self.root / ident
        self.update(ident, render='running', upload='waiting', message='')
        try:
            if not (folder / 'items.json').is_file():
                with Ledger(folder, batch, create=True) as ledger:
                    ledger.db.executescript("""
                        CREATE TABLE IF NOT EXISTS cloud_arrivals(seq INTEGER PRIMARY KEY,number INTEGER UNIQUE);
                        CREATE TRIGGER IF NOT EXISTS cloud_arrival AFTER INSERT ON files BEGIN
                            INSERT INTO cloud_arrivals(number) SELECT NEW.number
                            WHERE NOT EXISTS(SELECT 1 FROM cloud_arrivals WHERE number=NEW.number);
                        END;
                    """)
                    last = 0.0
                    class Stream:
                        def product(_, entries):
                            nonlocal last
                            # Resumed products can be replayed. Count committed unique files.
                            if time.monotonic() - last >= .4:
                                count = ledger.db.execute('SELECT MAX(seq) FROM cloud_arrivals').fetchone()[0]
                                self.update(ident, generated=count)
                                last = time.monotonic()
                            self.schedule(ident)
                    if 'localOutput' in batch:
                        self._render_local(plan, folder, ledger, Stream())
                    else:
                        self.service.nas._render(plan, folder, Stream(), ledger, cloud=True)
            self.update(ident, render='complete', generated=len(batch['rows']))
            self.schedule(ident)
        except BaseException as exc:
            self.hold(ident)
            self.update(ident, render='interrupted', message=str(exc) or '套图已中断，可以继续本批')
            raise

    def _render_local(self, plan, folder, ledger, stream):
        batch = plan['cloud']
        rows = batch['rows']
        root = Path(batch['localOutput'])
        ledger.db.execute('CREATE TABLE IF NOT EXISTS cloud_sources(number INTEGER PRIMARY KEY,path TEXT NOT NULL UNIQUE)')
        first = {(row['template'], row['source']): number for number, row in enumerate(rows, 1) if row['slot'] == 1}
        slots = [len(scenes) for _, scenes in plan['scene_numbers']]

        def product(index, directory, key, record, *, reused=False):
            if directory is None or root not in directory.parents or directory.resolve() != directory:
                raise ValueError('成品目录与本批保存位置不符')
            names = record['outputs']
            start = first[index, key]
            if len(names) != slots[index]:
                raise ValueError('本套图位与原任务不符')
            expected = rows[start-1:start-1+len(names)]
            for name, row in zip(names, expected):
                relative = Path(name).as_posix()
                if row['file'] != relative and not (len(plan['templates']) > 1 and
                        plan['flat_plans'] is None and row['file'].partition('/')[2] == relative):
                    raise ValueError('本地图片命名与云图记录不一致：' + name)
            entries = ledger.product(record, names, rows, reused=reused, local_root=directory,
                                     numbers=range(start, start + len(names)))
            stream.product(entries)

        self.service.run_local_batch(plan, on_product=product)
        self.service.nas._checkpoint()
        results = self.service.task['results']
        if not results or any(h['counts']['failed'] for h in self.service.history if h.get('cloudId') == batch['exportId']):
            raise ValueError('部分套图未完成，可继续本批')
        items = [dict(file=file, sku=sku, slot=slot, sha256=sha) for file, sku, slot, sha in
                 ledger.db.execute('SELECT file,sku,slot,sha FROM files ORDER BY number')]
        nas_export.check_inventory(rows, items)
        workbook = (Path(results[0]) / '产品图片链接.xlsx' if len(results) == 1
                    else root / f"产品图片链接-{batch['exportId']}.xlsx")
        self.update(batch['exportId'], workbookPath=str(workbook), resultDirectories=results.copy())
        engine.write_json(folder / 'items.json', items)

    def schedule(self, ident):
        with self.service.lock:
            if self.closed or self.jobs[ident]['upload'] not in ('waiting','running') or ident == self.active:
                return
            if ident not in self.waiting:
                self.waiting.append(ident)
            self._dispatch()

    def _dispatch(self):
        if self.closed or self.active or not self.waiting:
            return
        ident = self.active = self.waiting.pop(0)
        threading.Thread(target=self._transfer, args=(ident,), daemon=True, name='cloud-'+ident[:8]).start()

    def _transfer(self, ident):
        folder = self.root / ident
        process = None
        try:
            batch = read_json(folder / 'upload-plan.json')
            session = self.session(batch['operatorId'])
            auth = dict(token=session['token'], owner=session['user']['id'], deviceId=self.device)
            node = os.environ.get('MOCKUP_NODE') or shutil.which('node')
            if not node:
                raise ValueError('云图上传运行时缺失')
            with self.service.lock:
                if self.closed or self.jobs[ident]['upload'] == 'paused':
                    return
                self.update(ident, upload='running')
                process = self.process = subprocess.Popen([node, str(RUNTIME/'upload.cjs'), str(folder)],
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                    encoding='utf-8', errors='replace', env=dict(os.environ, ELECTRON_RUN_AS_NODE='1'),
                    creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
            process.stdin.write(json.dumps(auth)+'\n')
            process.stdin.flush()
            failure = '上传进程已中断，可继续本批'
            last = 0.0
            for line in process.stdout:
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if 'error' in event:
                    failure = event['error']
                if 'confirmed' in event and time.monotonic() - last >= .3:
                    self.update(ident, **{k:event[k] for k in ('confirmed','completeSets','partialSets')})
                    last = time.monotonic()
            if process.wait() != 0:
                raise ValueError(f'{failure}（退出码 {process.returncode}）')
            batch = read_json(folder / 'plan.json')['cloud']
            if 'localOutput' in batch:
                destination = Path(self.jobs[ident]['workbookPath'])
                if Path(batch['localOutput']) not in destination.parents:
                    raise ValueError('本批 Excel 的保存位置无效')
                assemble(folder, batch, self.api, destination)
                self.update(ident, confirmed=len(batch['rows']), completeSets=self.jobs[ident]['setCount'],
                            partialSets=0, upload='ready', message='')
                return
            raw = assemble(folder, batch, self.api)
            self.update(ident, confirmed=len(batch['rows']), completeSets=self.jobs[ident]['setCount'], partialSets=0,
                        upload='ready', cleanup='pending', message='')
            try:
                with Ledger(folder, batch) as ledger:
                    ledger.bind(raw)
                    ledger.cleanup(self.service.root, raw, lambda _: None, lambda: None, lambda _: None,
                                   threading.Lock(), cloud=True)
                self.update(ident, cleanup='done')
            except Exception as exc:
                self.update(ident, cleanup='pending', message='Excel 已生成，本机成品清理待检查：' + str(exc))
        except Exception as exc:
            with self.service.lock:
                if self.jobs[ident]['upload'] != 'paused':
                    self.update(ident, upload='failed', message=str(exc))
        finally:
            if process:
                if process.poll() is None:
                    process.terminate()
                process.wait()
                process.stdin.close()
                process.stdout.close()
            with self.service.lock:
                self.process = self.active = None
                self._dispatch()

    def hold(self, ident):
        with self.service.lock:
            if ident in self.waiting:
                self.waiting.remove(ident)
            if self.jobs[ident]['upload'] != 'ready':
                self.update(ident, upload='paused')
            if self.active == ident and self.process and self.process.poll() is None:
                try:
                    self.process.stdin.write('pause\n')
                    self.process.stdin.flush()
                except (BrokenPipeError,OSError):
                    pass

    def stop(self, closing=False):
        with self.service.lock:
            self.closed = closing
            for ident in list(self.waiting) + ([self.active] if self.active else []):
                self.hold(ident)
            for ident, job in self.jobs.items():
                if job['render'] == 'running' and job['upload'] == 'waiting':
                    self.hold(ident)

    def command(self, ident, action):
        with self.service.lock:
            job = self.jobs.get(ident)
            if not job:
                raise ValueError('找不到本批云图导出记录')
            if action == 'pause' and job['upload'] in ('running','waiting'):
                self.hold(ident)
            elif action == 'open' and job['upload'] == 'ready':
                os.startfile(job.get('workbookPath') or self.root / ident / '产品图片链接.xlsx')
            elif action == 'retry' and job['upload'] in ('failed','interrupted','paused'):
                if self.active == ident:
                    raise ValueError('正在收尾，请稍后继续')
                plan = read_json(self.root / ident / 'plan.json')
                if job['render'] == 'interrupted' and not (self.root / ident / 'items.json').exists():
                    if job['queueId']:
                        self.service.queue.command('retry', job['queueId'])
                        self.service.queue.command('start')
                    else:
                        self.service.start('batch', lambda: self.run(plan), cloud_id=ident)
                else:
                    self.update(ident, upload='waiting', message='')
                    if job['generated'] or job['render'] == 'complete':
                        self.schedule(ident)
            else:
                raise ValueError('本批当前状态不支持这个操作')
        return {'ok':True}

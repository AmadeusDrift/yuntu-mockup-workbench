"""One append-only render ledger and one native Yuntu upload task per export."""
import hashlib
import json
import os
import re
import secrets
import shutil
import sqlite3
import subprocess
import threading
import time
import uuid
from contextlib import closing, suppress
from itertools import accumulate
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


class RetryableUploadError(Exception):
    pass


def read_json(path):
    return json.loads(path.read_text(encoding='utf-8'))


def receipt_links(folder, batch, origin):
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
    return items, links


def checkpoint_links(folder, batch, origin):
    """Expose remotely confirmed members of an interrupted or in-flight upload."""
    path = folder / 'cloud.sqlite3'
    if not path.is_file():
        return {}
    owner = batch['owner']
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=.2)) as db:
        header = db.execute('SELECT meta FROM checkpoint WHERE owner=?', (owner,)).fetchone()
        if not header:
            return {}
        meta = json.loads(header[0])
        if (meta.get('ownerId'), meta.get('clientTaskId'), meta.get('groupId')) != (owner, batch['batchId'], batch['groupId']):
            return {}
        links = {}
        used_ids = set()
        for number, raw in db.execute('SELECT itemId,data FROM checkpoint_item WHERE owner=?', (owner,)):
            if not isinstance(number, str) or not re.fullmatch('[1-9][0-9]{0,8}', number):
                continue
            number = int(number)
            if number > len(batch['rows']):
                continue
            item = json.loads(raw)
            fid, url, digest = item.get('fileId'), item.get('url'), item.get('sha256')
            if (item.get('status') != 'success' or item.get('id') != str(number)
                    or item.get('relativePath') != batch['rows'][number - 1]['file']
                    or not isinstance(digest, str) or not nas_protocol.HASH.fullmatch(digest)
                    or not isinstance(fid, str) or fid in used_ids or not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', fid)
                    or url != origin.rstrip('/') + '/img/' + fid):
                continue
            links[number] = digest, url
            used_ids.add(fid)
        return links


def assemble(folder, batch, origin, destination=None):
    items, links = receipt_links(folder, batch, origin)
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
    retry_delays = (2, 8, 30)

    def __init__(self, service):
        self.service = service
        self.root = service.root / 'cloud-exports'
        self.root.mkdir(exist_ok=True)
        self.api = read_json(RUNTIME / 'server.json')['apiBase'].rstrip('/')
        if urlsplit(self.api).scheme != 'https':
            raise ValueError('云图服务地址无效')
        self.jobs = {}
        self.waiting = []
        self.retry_timers = {}
        self.live_telemetry = None
        self.active = self.process = None
        self.sessions = {}
        self.auth_lock = threading.Lock()
        self.closed = False
        self.checked_service = None
        self.device = service._read('cloud-device.json', '') or str(uuid.uuid4())
        service.save('cloud-device.json', self.device)
        for path in self.root.glob('*/status.json'):
            if service.batch_cleanup.cloud_stopped(path.parent.name):
                continue
            job = read_json(path)
            if job['exportId'] != path.parent.name or not re.fullmatch('[a-f0-9]{32}', path.parent.name):
                continue
            sealed = (path.parent / 'items.json').is_file()
            if job['render'] == 'running':
                job['render'] = 'complete' if sealed else 'interrupted'
                if job['render'] == 'complete':
                    job['generated'] = job['imageCount']
            if 'groupImageCounts' not in job:
                plan_file = path.parent / 'upload-plan.json'
                if plan_file.is_file():
                    with suppress(OSError, ValueError, KeyError):
                        self._group_plan(job, read_json(plan_file))
            if 'groupImageCounts' in job and job['render'] == 'complete':
                job['groupGenerated'] = job['groupImageCounts'].copy()
            if job['upload'] in ('running', 'waiting', 'retrying', 'assembling') and job['render'] != 'queued':
                if sealed and job['render'] == 'complete':
                    job.update(upload='waiting', message='')
                    self.waiting.append(job['exportId'])
                else:
                    job['upload'] = 'interrupted'
                job['retryAt'] = None
            self.jobs[path.parent.name] = job
        self.waiting.sort(key=lambda ident: self.jobs[ident]['created'])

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
            failure = RetryableUploadError if exc.code in (408, 429, 500, 502, 503, 504) else ValueError
            raise failure('云图服务：' + str(detail)) from exc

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
            if self.service.batch_cleanup.cloud_stopped(ident):
                raise ValueError('这批本地任务已移除')
            if ident in self.jobs:
                return
            folder = self.root / ident
            folder.mkdir(exist_ok=True)
            plan_file = folder / 'plan.json'
            if plan_file.is_file():
                if read_json(plan_file)['cloud'] != batch:
                    raise ValueError('本机云图计划与本批身份不一致')
            else:
                engine.write_json(plan_file, plan)
            slots = [len(selected) for _, selected in plan['scene_numbers']]
            upload_plan = {k:v for k,v in batch.items() if k != 'rows'}
            upload_plan.update(slots=slots, artworks=len(plan['files']), imageCount=len(batch['rows']))
            if 'explicit' in plan:
                upload_plan['groupArtworks'] = [len(group) for group in plan['explicit']['products']]
            engine.write_json(folder / 'upload-plan.json', upload_plan)
            job = {k: batch[k] for k in ('exportId','operatorId','groupLabel','product','archiveDate')}
            if 'localOutput' in batch:
                job['output'] = batch['localOutput']
            job.update(queueId=queue_id, imageCount=len(batch['rows']), templates=[t['name'] for t in plan['templates']],
                       generated=0, confirmed=0, setCount=sum(upload_plan.get('groupArtworks', [len(plan['files'])] * len(slots))),
                       completeSets=0, partialSets=0, render='queued', upload='waiting', created=time.time(), message='')
            self._group_plan(job, upload_plan)
            engine.write_json(folder / 'status.json', job)
            self.jobs[ident] = job

    @staticmethod
    def _group_plan(job, plan):
        artworks = plan.get('groupArtworks', [plan['artworks']] * len(plan['slots']))
        job.update(groupImageCounts=[width * count for width, count in zip(plan['slots'], artworks)],
                   groupSetCount=plan['artworks'], groupSetCounts=artworks)
        if job['generated'] == 0:
            job['groupGenerated'] = [0 for _ in plan['slots']]
        if job['upload'] == 'ready' or job['confirmed'] == 0:
            ready = job['upload'] == 'ready'
            job['groupConfirmed'] = [dict(confirmed=total if ready else 0, completeSets=count if ready else 0,
                                          partialSets=0) for total, count in zip(job['groupImageCounts'], artworks)]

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
        totals = self.jobs[ident]['groupImageCounts']
        edges = [0, *accumulate(totals)]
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
                                generated = [ledger.db.execute('SELECT COUNT(*) FROM files WHERE number>? AND number<=?',
                                                               bounds).fetchone()[0] for bounds in zip(edges, edges[1:])]
                                self.update(ident, generated=sum(generated), groupGenerated=generated)
                                last = time.monotonic()
                            self.schedule(ident)
                    if 'localOutput' in batch:
                        self._render_local(plan, folder, ledger, Stream())
                    else:
                        self.service.nas._render(plan, folder, Stream(), ledger, cloud=True)
            self.update(ident, render='complete', generated=len(batch['rows']), groupGenerated=totals.copy())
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
        ledger.db.execute('CREATE TABLE IF NOT EXISTS cloud_ownership(number INTEGER PRIMARY KEY,published INTEGER NOT NULL)')
        first = {}
        for number, row in enumerate(rows, 1):
            first.setdefault((row['template'], row['source']), number)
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
            entry = next((e for e in self.service.history if e['path'] == str(directory)), {})
            state_dir = directory if plan['flat_plans'] is None else directory / '.套图批次' / str(index + 1)
            owned = self.service.batch_cleanup.owned_ids(entry, directory, state_dir, key, record)
            entries = ledger.product(record, names, rows, reused=reused, local_root=directory, published_ids=owned,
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
            if (self.closed or self.service.batch_cleanup.cloud_stopped(ident)
                    or self.jobs[ident]['upload'] not in ('waiting','running') or ident == self.active):
                return
            if ident not in self.waiting:
                self.waiting.append(ident)
            self._dispatch()

    def _dispatch(self):
        while self.waiting and self.service.batch_cleanup.cloud_stopped(self.waiting[0]):
            self.waiting.pop(0)
        if self.closed or self.active or not self.waiting:
            return
        ident = self.active = self.waiting.pop(0)
        threading.Thread(target=self._transfer, args=(ident,), daemon=True, name='cloud-'+ident[:8]).start()

    def upload_queue(self):
        return dict(activeId=self.active, waitingIds=self.waiting.copy())

    def job_snapshots(self):
        snapshots = [job.copy() for job in self.jobs.values()]
        if self.live_telemetry:
            ident, received, metrics = self.live_telemetry
            if ident == self.active:
                for job in snapshots:
                    if job['exportId'] == ident and job['upload'] == 'running':
                        if time.monotonic() - received <= 3:
                            job['telemetry'] = metrics
                        else:
                            job['telemetryStale'] = True
                        break
        return snapshots

    def recover(self):
        with self.service.lock:
            self._dispatch()

    def _retry(self, ident, exc):
        job = self.jobs[ident]
        attempt = job.get('retryAttempt', 0)
        if self.closed or attempt >= len(self.retry_delays):
            return False
        delay = self.retry_delays[attempt]

        def requeue():
            with self.service.lock:
                if self.retry_timers.get(ident) is not timer or self.service.batch_cleanup.cloud_stopped(ident):
                    return
                self.retry_timers.pop(ident)
                self.update(ident, upload='waiting', retryAt=None, message='')
                self.waiting.append(ident)
                self._dispatch()

        timer = threading.Timer(delay, requeue)
        timer.daemon = True
        self.update(ident, upload='retrying', retryAttempt=attempt + 1, retryAt=time.time() + delay, message=str(exc))
        self.retry_timers[ident] = timer
        timer.start()
        return True

    def _transfer(self, ident):
        folder = self.root / ident
        try:
            with self.service.lock:
                if self.closed or self.jobs[ident]['upload'] == 'paused':
                    return
            if not ((folder / 'items.json').is_file() and (folder / 'urls.json').is_file()):
                process = self._start_upload(ident, folder)
                if process is None:
                    return
                self._read_upload(ident, process)
            with self.service.lock:
                if self.closed or self.jobs[ident]['upload'] == 'paused':
                    return
                self.update(ident, upload='assembling', deliveryStage='excel', message='')
            self._write_workbook(ident, folder)
        except Exception as exc:
            with self.service.lock:
                job = self.jobs[ident]
                if job['upload'] != 'paused':
                    temporary = isinstance(exc, (RetryableUploadError, TimeoutError, ConnectionError, error.URLError))
                    if job['upload'] == 'assembling' or not temporary or not self._retry(ident, exc):
                        self.update(ident, upload='failed', retryAt=None, message=str(exc))
        finally:
            try:
                process = self.process
                if process:
                    if process.poll() is None:
                        process.terminate()
                    process.wait()
                    with suppress(BrokenPipeError):
                        process.stdin.close()
                    process.stdout.close()
            finally:
                with self.service.lock:
                    self.process = self.active = None
                    self.live_telemetry = None
                    self._dispatch()

    def _start_upload(self, ident, folder):
        try:
            batch = read_json(folder / 'upload-plan.json')
            session = self.session(batch['operatorId'])
        except (TimeoutError, ConnectionError, error.URLError) as exc:
            raise RetryableUploadError('暂时无法连接云图：' + str(exc)) from exc
        node = os.environ.get('MOCKUP_NODE') or shutil.which('node')
        if not node:
            raise ValueError('云图上传运行时缺失')
        with self.service.lock:
            if self.closed or self.jobs[ident]['upload'] == 'paused':
                return None
            self.update(ident, upload='running', deliveryStage='upload', message='')
            process = self.process = subprocess.Popen([node, str(RUNTIME/'upload.cjs'), str(folder)],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                encoding='utf-8', errors='replace', env=dict(os.environ, ELECTRON_RUN_AS_NODE='1'),
                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
            auth = dict(token=session['token'], owner=session['user']['id'], deviceId=self.device)
            process.stdin.write(json.dumps(auth) + '\n')
            process.stdin.flush()
            return process

    def _read_upload(self, ident, process):
        failure, progress = None, None
        last = 0.0
        for line in process.stdout:
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if not isinstance(event, dict):
                continue
            if isinstance(event.get('error'), str):
                failure = event['error']
            if 'telemetry' in event:
                metrics = event['telemetry']
                with self.service.lock:
                    self.live_telemetry = (ident, time.monotonic(), metrics) if isinstance(metrics, dict) else None
            if all(type(event.get(k)) is int for k in ('confirmed', 'completeSets', 'partialSets')):
                progress = {k:event[k] for k in ('confirmed','completeSets','partialSets')}
                if isinstance(event.get('groupConfirmed'), list):
                    progress['groupConfirmed'] = event['groupConfirmed']
                if time.monotonic() - last >= .3:
                    if any(self.jobs[ident].get(key) != value for key, value in progress.items()):
                        self.update(ident, **progress)
                    progress = None
                    last = time.monotonic()
        if progress is not None:
            self.update(ident, **progress)
        if process.wait() != 0:
            temporary = failure is None or re.search(
                r'fetch failed|ECONNRESET|ETIMEDOUT|EAI_AGAIN|ENETUNREACH|网络连接失败|网络上传失败|存储连接中断|上传服务连接超时',
                failure, re.I)
            exception = RetryableUploadError if temporary else ValueError
            raise exception(f'{failure or "上传进程已中断"}（退出码 {process.returncode}）')

    def _write_workbook(self, ident, folder):
        batch = read_json(folder / 'plan.json')['cloud']
        delivered = dict(confirmed=len(batch['rows']), completeSets=self.jobs[ident]['setCount'],
                         partialSets=0, upload='ready', message='')
        job = self.jobs[ident]
        if 'groupImageCounts' in job:
            counts = job.get('groupSetCounts', [job['groupSetCount']] * len(job['groupImageCounts']))
            delivered['groupConfirmed'] = [dict(confirmed=total, completeSets=count, partialSets=0)
                                           for total, count in zip(job['groupImageCounts'], counts)]
        if 'localOutput' in batch:
            destination = Path(self.jobs[ident]['workbookPath'])
            if Path(batch['localOutput']) not in destination.parents:
                raise ValueError('本批 Excel 的保存位置无效')
            assemble(folder, batch, self.api, destination)
            self.update(ident, **delivered)
            return
        raw = assemble(folder, batch, self.api)
        self.update(ident, cleanup='pending', **delivered)
        try:
            with Ledger(folder, batch) as ledger:
                ledger.bind(raw)
                ledger.cleanup(self.service.root, raw, lambda _: None, lambda: None, lambda _: None,
                               threading.Lock(), cloud=True)
            self.update(ident, cleanup='done')
        except Exception as exc:
            self.update(ident, cleanup='pending', message='Excel 已生成，本机成品清理待检查：' + str(exc))

    def hold(self, ident):
        with self.service.lock:
            timer = self.retry_timers.pop(ident, None)
            if timer:
                timer.cancel()
            if ident in self.waiting:
                self.waiting.remove(ident)
            if self.jobs[ident]['upload'] not in ('ready', 'assembling'):
                self.update(ident, upload='paused', retryAt=None, message='')
            if self.active == ident and self.process and self.process.poll() is None:
                try:
                    self.process.stdin.write('pause\n')
                    self.process.stdin.flush()
                except (BrokenPipeError,OSError):
                    pass

    def stop(self, closing=False):
        with self.service.lock:
            self.closed = closing
            for ident in set(self.waiting) | self.retry_timers.keys() | ({self.active} if self.active else set()):
                self.hold(ident)
            for ident, job in self.jobs.items():
                if job['render'] == 'running' and job['upload'] == 'waiting':
                    self.hold(ident)

    def command(self, ident, action):
        with self.service.lock:
            if self.service.batch_cleanup.cloud_stopped(ident):
                raise ValueError('这批本地任务已移除')
            job = self.jobs.get(ident)
            if not job:
                raise ValueError('找不到本批云图导出记录')
            if action == 'pause' and job['upload'] in ('running','waiting','retrying'):
                self.hold(ident)
            elif action == 'prioritize' and ident in self.waiting:
                self.waiting.remove(ident)
                self.waiting.insert(0, ident)
                self._dispatch()
            elif action == 'start' and job['upload'] == 'waiting' and job['render'] in ('running', 'complete') and job['generated'] and ident != self.active:
                self.schedule(ident)
            elif action == 'open' and job['upload'] == 'ready':
                os.startfile(job.get('workbookPath') or self.root / ident / '产品图片链接.xlsx')
            elif action == 'retry' and job['upload'] in ('failed','interrupted','paused','retrying'):
                if self.active == ident:
                    raise ValueError('正在收尾，请稍后继续')
                timer = self.retry_timers.pop(ident, None)
                if timer:
                    timer.cancel()
                if job['render'] == 'interrupted' and not (self.root / ident / 'items.json').exists():
                    self.update(ident, retryAttempt=0, retryAt=None)
                    if job['queueId']:
                        self.service.queue.command('retry', job['queueId'])
                        self.service.queue.command('start')
                    else:
                        plan = read_json(self.root / ident / 'plan.json')
                        self.service.start('batch', lambda: self.run(plan), cloud_id=ident)
                else:
                    self.update(ident, upload='waiting', retryAttempt=0, retryAt=None, message='')
                    if job['generated'] or job['render'] == 'complete':
                        self.schedule(ident)
            else:
                raise ValueError('本批当前状态不支持这个操作')
        return {'ok':True}

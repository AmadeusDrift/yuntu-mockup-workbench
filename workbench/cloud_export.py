"""One append-only render ledger and one native Yuntu upload task per export."""
import hashlib
import http.client
import json
import os
import re
import secrets
import shutil
import sqlite3
import ssl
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
DEFAULT_IMAGE_ORIGINS = ('https://img.htcerp.app',)
ALLOWED_IMAGE_EXTENSIONS = frozenset({'.jpg', '.png', '.webp'})
_FILE_ID_RE = re.compile(r'[A-Za-z0-9_-]{1,128}')
PSD_OPERATOR = 'mockup-psd'
PSD_GROUP = 'mockup-carousel'
EXCEL_LOCKED_MESSAGE = '图片已全部上传到云图，但汇总表格正被 Excel/WPS 占用；请关闭表格后点击“仅重新生成表格”。'

_AUTH_EXCLUDED_RE = re.compile(
    r'存储拒绝上传授权|上传签名已过期|signature[\s_-]*expired|RequestExpired|'
    r'无上传权限|无权限|权限不足|账号已禁用|账号已被禁用|禁止访问|permission denied|'
    r'deviceProof|access denied',
    re.I,
)
_AUTH_401_RE = re.compile(
    r'(?:HTTP|status|code|请求失败|返回|云图服务)\s*[:=：]?\s*401\b|'
    r'\b401\s+unauthorized\b|'
    r'\bunauthorized\b|\bunauthenticated\b|'
    r'未登录|登录(?:已)?过期|登录失效|会话(?:已)?过期|会话失效|'
    r'令牌(?:已)?过期|令牌(?:无效|失效)|token\s*(?:expired|invalid|revoked)|'
    r'(?:invalid|expired)\s*token|jwt\s*(?:expired|invalid)|'
    r'认证(?:已)?过期|认证失效|身份(?:已)?过期|请重新登录',
    re.I,
)
_AUTH_403_EXPIRED_RE = re.compile(
    r'登录(?:已)?过期|登录失效|会话(?:已)?过期|会话失效|'
    r'令牌(?:已)?过期|令牌(?:无效|失效)|'
    r'token\s*(?:expired|invalid|revoked)|(?:invalid|expired)\s*token|'
    r'jwt\s*(?:expired|invalid)|'
    r'认证(?:已)?过期|认证失效|身份(?:已)?过期|请重新登录|'
    r'\bunauthorized\b|\bunauthenticated\b',
    re.I,
)
_NON_RETRYABLE_UPLOAD_RE = re.compile(
    r'本批成品已被替换|本批文件已缺失或变化|成品发生变化|源文件已变化|源图片已变化|'
    r'断点记录与套图成品不符|本批成品目录已移动|本批成品路径已改变|本批 JPG 不在原保存目录内|'
    r'本批缺少已登记成品|云图批次或账号不符|云图批次身份不一致|本批业务账号已变化|'
    r'本批套图数量与图位设置不一致|图片编号超出本批范围|云图套图任务无效|尚无已完成的套图|'
    r'存储拒绝上传授权|无权限|权限不足|无上传权限|账号已禁用|permission denied|'
    r'\b(?:EACCES|EPERM|ENOENT|EISDIR|ENOTDIR|ENOSPC|EDQUOT)\b|磁盘空间不足|'
    r'参数无效|参数错误|请求参数|invalid param|bad request|上传地址不受信任|'
    r'本机设备标识异常|本机服务地址异常|上传请求头无效|校验值与本机记录不符|无法读取源文件|'
    r'(?:HTTP|请求失败|返回|status)\s*[:=]?\s*(?:400|403|404|405|409|410|413|415|422)\b',
    re.I,
)
_RETRYABLE_UPLOAD_RE = re.compile(
    r'fetch failed|ECONNRESET|ECONNABORTED|ECONNREFUSED|ETIMEDOUT|ENOTFOUND|EAI_AGAIN|'
    r'ENETUNREACH|EHOSTUNREACH|EPIPE|ERR_STREAM_PREMATURE_CLOSE|ERR_SOCKET_CONNECTION_TIMEOUT|'
    r'ERR_TLS_|UND_ERR|socket hang up|socket closed|other side closed|connection reset|'
    r'connection aborted|connection refused|connection closed|network error|network timeout|'
    r'timed?\s*out|tls|ssl|handshake|premature close|unexpected eof|disconnected|'
    r'too many requests|bad gateway|service unavailable|gateway timeout|internal server error|'
    r'request timeout|rate limit|网络连接失败|网络上传失败|存储连接中断|上传服务连接超时|'
    r'连接存储超时|传输时限|没有传输进展|请求超时|连接超时|读取超时|网络异常|网络中断|断流|'
    r'连接被重置|连接已断开|暂时无法连接|稍后重试|上传签名已过期|限流|服务器繁忙|'
    r'(?:HTTP|请求失败|返回|status|code)\s*[:=]?\s*(?:408|429|500|502|503|504)\b|'
    r'\b(?:408\s+request|429\s+too\s+many|500\s+internal|502\s+bad|503\s+service|504\s+gateway)\b',
    re.I,
)


class RetryableUploadError(Exception):
    pass


class AuthExpiredUploadError(Exception):
    pass


def read_json(path):
    return json.loads(path.read_text(encoding='utf-8'))


def _normalize_image_origin(entry):
    if not isinstance(entry, str):
        return None
    origin = entry.strip().rstrip('/')
    parts = urlsplit(origin)
    if (parts.scheme != 'https' or not parts.netloc or parts.username or parts.password
            or parts.path or parts.query or parts.fragment):
        return None
    return origin


def _parse_image_origins(config):
    if not isinstance(config, dict):
        raise ValueError('云图服务配置无效')
    raw = config.get('imageBases')
    if raw is None:
        raw = config.get('publicImageBases')
    if raw is None:
        return DEFAULT_IMAGE_ORIGINS
    if not isinstance(raw, list):
        raise ValueError('云图图片域名配置无效')
    origins = []
    for entry in raw:
        origin = _normalize_image_origin(entry)
        if origin is None:
            raise ValueError('云图图片域名配置无效')
        if origin not in origins:
            origins.append(origin)
    return tuple(origins)


def _configured_image_origins():
    config_path = RUNTIME / 'server.json'
    if config_path.is_file():
        return _parse_image_origins(read_json(config_path))
    return DEFAULT_IMAGE_ORIGINS


def _expected_image_ext(filename=''):
    if not filename:
        return '.jpg'
    if not isinstance(filename, str):
        return None
    suffix = Path(filename).suffix.lower()
    if not suffix:
        return '.jpg'
    if suffix in ALLOWED_IMAGE_EXTENSIONS:
        return suffix
    return None


def _is_valid_cloud_url(url, fid, api_origin, image_origins=None, filename=''):
    if not isinstance(url, str) or not url:
        return False
    if not isinstance(fid, str) or not _FILE_ID_RE.fullmatch(fid):
        return False
    if isinstance(api_origin, str):
        api_base = api_origin.strip().rstrip('/')
        if api_base and url == f'{api_base}/img/{fid}':
            return True
    ext = _expected_image_ext(filename)
    if ext is None:
        return False
    candidates = _configured_image_origins() if image_origins is None else image_origins
    if isinstance(candidates, str):
        candidates = (candidates,)
    for entry in candidates:
        img_origin = _normalize_image_origin(entry)
        if img_origin and url == f'{img_origin}/{fid}{ext}':
            return True
    return False


def _validate_receipt_data(items, receipt, batch, origin, image_origins=None):
    if not isinstance(receipt, dict):
        raise ValueError('云图回执格式无效')
    rows = receipt['rows']
    if not isinstance(rows, list) or receipt['exportId'] != batch['exportId'] or len(rows) != len(items):
        raise ValueError('云图回执与本次导出不符')
    if image_origins is None:
        image_origins = _configured_image_origins()
    links, ids = {}, set()
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError('云图回执条目无效')
        number, fid = row['number'], row['fileId']
        if type(number) is not int or not 1 <= number <= len(items) or number in links:
            raise ValueError('云图回执图位无效或重复')
        item = items[number - 1]
        if (row['file'] != item['file'] or row['sha256'] != item['sha256']
                or not isinstance(fid, str) or fid in ids
                or not _is_valid_cloud_url(row.get('url'), fid, origin, image_origins, filename=item['file'])):
            raise ValueError('云图链接与本批成品记录不符')
        ids.add(fid)
        links[number] = row['url']
    return links


def receipt_links(folder, batch, origin, image_origins=None):
    items = read_json(folder / 'items.json')
    nas_export.check_inventory(batch['rows'], items)
    receipt = read_json(folder / 'urls.json')
    links = _validate_receipt_data(items, receipt, batch, origin, image_origins=image_origins)
    return items, links


def checkpoint_links(folder, batch, origin, image_origins=None):
    """Expose remotely confirmed members of an interrupted or in-flight upload."""
    path = folder / 'cloud.sqlite3'
    if not path.is_file():
        return {}
    if image_origins is None:
        image_origins = _configured_image_origins()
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
            expected_file = batch['rows'][number - 1]['file']
            fid, url, digest = item.get('fileId'), item.get('url'), item.get('sha256')
            if (item.get('status') != 'success' or item.get('id') != str(number)
                    or item.get('relativePath') != expected_file
                    or not isinstance(digest, str) or not nas_protocol.HASH.fullmatch(digest)
                    or not isinstance(fid, str) or fid in used_ids
                    or not _is_valid_cloud_url(url, fid, origin, image_origins, filename=expected_file)):
                continue
            links[number] = digest, url
            used_ids.add(fid)
        return links


def assemble(folder, batch, origin, destination=None, image_origins=None):
    items, links = receipt_links(folder, batch, origin, image_origins=image_origins)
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
    retry_delays = (2, 5, 15, 30, 60)
    excel_retry_delays = (0.3, 0.8)
    persist_interval = 0.8
    process_terminate_timeout = 5.0
    process_exit_timeout = 10.0
    stall_timeout = 120.0
    max_auth_refreshes = 2
    auth_refresh_delay = 0.5
    state_fields = frozenset({'render', 'upload', 'deliveryStage', 'cleanup', 'retryAt', 'workbookPath'})

    def __init__(self, service):
        self.service = service
        self.root = service.root / 'cloud-exports'
        self.root.mkdir(exist_ok=True)
        server_config = read_json(RUNTIME / 'server.json')
        self.api = server_config['apiBase'].rstrip('/')
        if urlsplit(self.api).scheme != 'https':
            raise ValueError('云图服务地址无效')
        self.image_origins = _parse_image_origins(server_config)
        self.jobs = {}
        self.waiting = []
        self.retry_timers = {}
        self.cleanup_threads = {}
        self.live_telemetry = None
        self.active = self.process = None
        self.sessions = {}
        self._session_epochs = {}
        self._last_persisted = {}
        self._dirty_jobs = set()
        self._auth_failed_jobs = set()
        self._pause_timers = {}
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
            job.setdefault('retryAttempt', 0)
            job.setdefault('retryAt', None)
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

    @staticmethod
    def _is_auth_error(detail, *, status=None, kind=None):
        if kind in ('local', 'auth', 'signature-expired'):
            return False
        if status is not None and status not in (401, 403):
            return False
        text = str(detail or '')
        if _AUTH_EXCLUDED_RE.search(text):
            return False
        if status == 401:
            return True
        if status == 403:
            return bool(_AUTH_403_EXPIRED_RE.search(text))
        if _AUTH_401_RE.search(text):
            return True
        if re.search(r'(?:HTTP|status|code|请求失败|返回|云图服务)\s*[:=：]?\s*403\b', text) and _AUTH_403_EXPIRED_RE.search(text):
            return True
        return False

    @staticmethod
    def _is_retryable_upload_error(failure, *, status=None, kind=None):
        if failure is None:
            return True
        if kind in ('local', 'auth'):
            return False
        if status in (400, 403, 404, 405, 409, 410, 413, 415, 422):
            return False
        text = str(failure)
        if _NON_RETRYABLE_UPLOAD_RE.search(text):
            return False
        if status in (408, 429, 500, 502, 503, 504) or kind in ('network', 'timeout'):
            return True
        return bool(_RETRYABLE_UPLOAD_RE.search(text))

    def invalidate_session(self, operator=None):
        with self.auth_lock:
            if operator is None:
                for key in list(self.sessions):
                    self._session_epochs[key] = self._session_epochs.get(key, 0) + 1
                self.sessions.clear()
            else:
                self.sessions.pop(operator, None)
                self._session_epochs[operator] = self._session_epochs.get(operator, 0) + 1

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
                body_data = json.load(exc)
                detail = body_data['error'] if isinstance(body_data, dict) and 'error' in body_data else str(exc.code)
            except (KeyError, ValueError, TypeError, OSError):
                detail = str(exc.code)
            if self._is_auth_error(detail, status=exc.code):
                raise AuthExpiredUploadError('云图服务：' + str(detail)) from exc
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
            if entry and time.monotonic() - entry[0] <= 20 * 3600:
                return entry[1]
            epoch = self._session_epochs.get(operator, 0)
            payload = {'username': operator, 'deviceId': self.device}
            if operator == PSD_OPERATOR:
                proof = self.service._read('cloud-device-proof.json', '')
                if not proof:
                    proof = secrets.token_hex(32)
                    self.service.save('cloud-device-proof.json', proof)
                payload['deviceProof'] = proof
        data = self._call('mockup-entry' if operator == PSD_OPERATOR else 'operator-entry', payload)
        with self.auth_lock:
            if self._session_epochs.get(operator, 0) == epoch:
                self.sessions[operator] = (time.monotonic(), data)
        return data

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
        skip_excel = value.get('skip_excel_export', False)
        if type(skip_excel) is not bool:
            raise ValueError('skip_excel_export 须为布尔值')
        rows = nas_export.product_rows(plan, files, cloud=True, local_layout=persistent)
        if not rows:
            raise ValueError('本批没有可导出的图片')
        return dict(exportId=uuid.uuid4().hex, batchId=str(uuid.uuid4()), owner=owner,
                    operatorId=operator, groupId=group['id'], groupLabel=group['name'], product=product,
                    archiveDate=nas_export.admission_date(), rows=rows,
                    **({'localOutput': plan['output']} if persistent else {}),
                    **({'skip_excel_export': True} if skip_excel else {}))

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
            upload_plan = {k:v for k,v in batch.items() if k not in ('rows', 'skip_excel_export')}
            upload_plan.update(slots=slots, artworks=len(plan['files']), imageCount=len(batch['rows']))
            if 'explicit' in plan:
                upload_plan['groupArtworks'] = [len(group) for group in plan['explicit']['products']]
            engine.write_json(folder / 'upload-plan.json', upload_plan)
            job = {k: batch[k] for k in ('exportId','operatorId','groupLabel','product','archiveDate')}
            if 'localOutput' in batch:
                job['output'] = batch['localOutput']
            if batch.get('skip_excel_export'):
                job['skipExcelExport'] = True
                job['workbookPath'] = None
            job.update(queueId=queue_id, imageCount=len(batch['rows']), templates=[t['name'] for t in plan['templates']],
                       generated=0, confirmed=0, setCount=sum(upload_plan.get('groupArtworks', [len(plan['files'])] * len(slots))),
                       completeSets=0, partialSets=0, render='queued', upload='waiting',
                       retryAttempt=0, retryAt=None, created=time.time(), message='')
            self._group_plan(job, upload_plan)
            engine.write_json(folder / 'status.json', job)
            self._last_persisted[ident] = time.monotonic()
            self._dirty_jobs.discard(ident)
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

    def update(self, ident, *, persist=True, **changes):
        with self.service.lock:
            job = self.jobs[ident]
            state_changed = any(key in self.state_fields and job.get(key) != value for key, value in changes.items())
            job.update(changes)
            now = time.monotonic()
            last = self._last_persisted.get(ident)
            due = last is None or now - last >= self.persist_interval
            if persist or state_changed or due:
                engine.write_json(self.root / ident / 'status.json', job)
                self._last_persisted[ident] = now
                self._dirty_jobs.discard(ident)
            else:
                self._dirty_jobs.add(ident)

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
                                self.update(ident, persist=False, generated=sum(generated), groupGenerated=generated)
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

        def product(index, directory, key, record, *, reused=False, repaired=None):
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
                                     numbers=range(start, start + len(names)), repaired=repaired)
            stream.product(entries)

        self.service.run_local_batch(plan, on_product=product)
        self.service.nas._checkpoint()
        results = self.service.task['results']
        if not results or any(h['counts']['failed'] for h in self.service.history if h.get('cloudId') == batch['exportId']):
            raise ValueError('部分套图未完成，可继续本批')
        if 'explicit' in plan:
            import batch_contract
            check = batch_contract.verify_completed_batch(self.service, plan)
            if not check['ok']:
                raise ValueError('成品文件或产品账本不完整，无法封存上传：' + '；'.join(check['reasons'][:3]))
        items = [dict(file=file, sku=sku, slot=slot, sha256=sha) for file, sku, slot, sha in
                 ledger.db.execute('SELECT file,sku,slot,sha FROM files ORDER BY number')]
        nas_export.check_inventory(rows, items)
        if batch.get('skip_excel_export'):
            self.update(batch['exportId'], workbookPath=None, resultDirectories=results.copy())
        else:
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
                if (self.closed or ident not in self.jobs or self.retry_timers.get(ident) is not timer
                        or self.service.batch_cleanup.cloud_stopped(ident)):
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

    def _terminate_process(self, process, timeout=None):
        if process is None:
            return
        wait_limit = self.process_terminate_timeout if timeout is None else timeout
        try:
            if process.poll() is None:
                with suppress(OSError):
                    process.terminate()
                try:
                    process.wait(timeout=wait_limit)
                except subprocess.TimeoutExpired:
                    with suppress(OSError):
                        process.kill()
                    if os.name == 'nt' and getattr(process, 'pid', None):
                        with suppress(OSError, subprocess.SubprocessError):
                            subprocess.run(
                                ['taskkill', '/F', '/T', '/PID', str(process.pid)],
                                stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL,
                                timeout=5,
                                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
                            )
                    with suppress(subprocess.TimeoutExpired, OSError):
                        process.wait(timeout=2)
            else:
                with suppress(subprocess.TimeoutExpired, OSError):
                    process.wait(timeout=1)
        finally:
            for stream in (getattr(process, 'stdin', None), getattr(process, 'stdout', None)):
                if stream is not None:
                    with suppress(BrokenPipeError, OSError, ValueError):
                        stream.close()

    def _cancel_pause_timer(self, process):
        if process is None:
            return
        with self.service.lock:
            timer = self._pause_timers.pop(id(process), None)
        if timer is not None:
            timer.cancel()

    def _cleanup_process(self, expected=None):
        with self.service.lock:
            if expected is not None:
                process = expected
                if self.process is expected:
                    self.process = None
            else:
                process = self.process
                self.process = None
            timer = self._pause_timers.pop(id(process), None) if process is not None else None
        if timer is not None:
            timer.cancel()
        if process is not None:
            self._terminate_process(process)

    def _flush_dirty(self, ident=None):
        with self.service.lock:
            targets = [ident] if ident is not None else list(self._dirty_jobs)
            for item in targets:
                if item in self._dirty_jobs:
                    if item in self.jobs:
                        with suppress(OSError):
                            engine.write_json(self.root / item / 'status.json', self.jobs[item])
                            self._last_persisted[item] = time.monotonic()
                    self._dirty_jobs.discard(item)

    def _job_operator(self, ident, folder):
        job = self.jobs.get(ident)
        if job and job.get('operatorId'):
            return job['operatorId']
        with suppress(OSError, ValueError, KeyError, TypeError):
            return read_json(folder / 'upload-plan.json').get('operatorId')
        return None

    def _has_valid_receipt(self, ident, folder):
        items_path = folder / 'items.json'
        urls_path = folder / 'urls.json'
        if not items_path.is_file() or not urls_path.is_file():
            return False
        try:
            batch = read_json(folder / 'plan.json')['cloud']
        except OSError as exc:
            raise RetryableUploadError('暂时无法读取云图计划，请稍后重试：' + str(exc)) from exc
        if batch.get('exportId') != ident:
            raise ValueError('本机云图计划与本批身份不一致')
        try:
            items = read_json(items_path)
        except OSError as exc:
            raise RetryableUploadError('暂时无法读取成品清单，请稍后重试：' + str(exc)) from exc
        nas_export.check_inventory(batch['rows'], items)
        try:
            raw_urls = urls_path.read_bytes()
        except OSError as exc:
            raise RetryableUploadError('暂时无法读取云图回执，请稍后重试：' + str(exc)) from exc
        try:
            if not raw_urls:
                raise ValueError('云图回执为空')
            receipt = json.loads(raw_urls.decode('utf-8'))
            _validate_receipt_data(items, receipt, batch, self.api, image_origins=self.image_origins)
            return True
        except (UnicodeDecodeError, ValueError, KeyError, TypeError):
            with suppress(OSError):
                urls_path.unlink(missing_ok=True)
            with suppress(OSError):
                (folder / 'urls.tmp').unlink(missing_ok=True)
            return False

    def _transfer(self, ident):
        folder = self.root / ident
        try:
            auth_refreshes = 0
            while True:
                with self.service.lock:
                    if self.closed or self.jobs[ident]['upload'] == 'paused':
                        return
                if self._has_valid_receipt(ident, folder):
                    break
                before_confirmed = self.jobs[ident].get('confirmed', 0)
                try:
                    process = self._start_upload(ident, folder)
                    if process is None:
                        return
                    self._read_upload(ident, process)
                    break
                except AuthExpiredUploadError:
                    self._cleanup_process()
                    operator = self._job_operator(ident, folder)
                    if operator:
                        self.invalidate_session(operator)
                    if self.jobs[ident].get('confirmed', 0) > before_confirmed:
                        auth_refreshes = 0
                    auth_refreshes += 1
                    if auth_refreshes > self.max_auth_refreshes:
                        raise
                    with self.service.lock:
                        if self.closed or self.jobs[ident]['upload'] == 'paused':
                            return
                        self.update(ident, message='云图登录已过期，正在静默刷新会话续传…', persist=False)
                    if auth_refreshes > 1 and self.auth_refresh_delay > 0:
                        time.sleep(self.auth_refresh_delay)
            with self.service.lock:
                if self.closed or self.jobs[ident]['upload'] == 'paused':
                    return
                self._auth_failed_jobs.discard(ident)
                stage = 'receipt' if self.jobs[ident].get('skipExcelExport') else 'excel'
                self.update(ident, upload='assembling', deliveryStage=stage, retryAt=None, message='')
            self._write_workbook(ident, folder)
        except Exception as exc:
            with self.service.lock:
                job = self.jobs[ident]
                if job['upload'] != 'paused':
                    if isinstance(exc, AuthExpiredUploadError):
                        self._auth_failed_jobs.add(ident)
                    temporary = isinstance(exc, (RetryableUploadError, TimeoutError, ConnectionError,
                                                 error.URLError, ssl.SSLError, http.client.HTTPException))
                    if job['upload'] == 'assembling' or not temporary or not self._retry(ident, exc):
                        self.update(ident, upload='failed', retryAt=None, message=str(exc))
        finally:
            try:
                self._cleanup_process()
            finally:
                with self.service.lock:
                    self.process = self.active = None
                    self.live_telemetry = None
                    self._dispatch()

    def _start_upload(self, ident, folder):
        try:
            batch = read_json(folder / 'upload-plan.json')
            session = self.session(batch['operatorId'])
        except (TimeoutError, ConnectionError, error.URLError, ssl.SSLError, http.client.HTTPException) as exc:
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
        failure, failure_status, failure_kind = None, None, None
        progress = None
        last = 0.0
        prev_confirmed = self.jobs[ident].get('confirmed', 0)
        stalled = threading.Event()
        done = threading.Event()
        last_output = [time.monotonic()]
        watchdog_lock = threading.Lock()
        watchdog = [None]

        def on_watchdog():
            if done.is_set():
                return
            remaining = self.stall_timeout - (time.monotonic() - last_output[0])
            if remaining <= 0:
                stalled.set()
                self._cleanup_process(process)
            else:
                arm_watchdog(remaining)

        def arm_watchdog(delay=None):
            timeout = self.stall_timeout if delay is None else delay
            if done.is_set() or timeout <= 0:
                return
            timer = threading.Timer(timeout, on_watchdog)
            timer.daemon = True
            with watchdog_lock:
                if done.is_set():
                    return
                watchdog[0] = timer
            timer.start()

        arm_watchdog()
        try:
            try:
                for line in process.stdout:
                    last_output[0] = time.monotonic()
                    try:
                        event = json.loads(line)
                    except ValueError:
                        continue
                    if not isinstance(event, dict):
                        continue
                    if isinstance(event.get('error'), str):
                        failure = event['error']
                        failure_status = event.get('status') if isinstance(event.get('status'), int) else None
                        failure_kind = event.get('kind') if isinstance(event.get('kind'), str) else None
                    if 'telemetry' in event:
                        metrics = event['telemetry']
                        with self.service.lock:
                            self.live_telemetry = (ident, time.monotonic(), metrics) if isinstance(metrics, dict) else None
                    if all(type(event.get(k)) is int for k in ('confirmed', 'completeSets', 'partialSets')):
                        progress = {k: event[k] for k in ('confirmed', 'completeSets', 'partialSets')}
                        if isinstance(event.get('groupConfirmed'), list):
                            progress['groupConfirmed'] = event['groupConfirmed']
                        reset_retry = False
                        if event['confirmed'] > prev_confirmed:
                            prev_confirmed = event['confirmed']
                            if self.jobs[ident].get('retryAttempt', 0):
                                progress['retryAttempt'] = 0
                                reset_retry = True
                        if reset_retry or time.monotonic() - last >= .3:
                            if any(self.jobs[ident].get(key) != value for key, value in progress.items()):
                                self.update(ident, persist=False, **progress)
                            progress = None
                            last = time.monotonic()
            except (OSError, ValueError):
                with self.service.lock:
                    paused = self.closed or self.jobs.get(ident, {}).get('upload') == 'paused'
                if not stalled.is_set() and not paused:
                    raise
        finally:
            done.set()
            with watchdog_lock:
                if watchdog[0] is not None:
                    watchdog[0].cancel()
                    watchdog[0] = None
            self._cancel_pause_timer(process)
        if progress is not None:
            self.update(ident, persist=True, **progress)
        else:
            self._flush_dirty(ident)
        if stalled.is_set():
            raise RetryableUploadError('上传进程长时间无输出，已强制终止并重试')
        try:
            returncode = process.wait(timeout=self.process_exit_timeout)
        except subprocess.TimeoutExpired as exc:
            self._cleanup_process(process)
            raise RetryableUploadError('上传进程退出超时，已强制终止') from exc
        if returncode != 0:
            if failure is not None and self._is_auth_error(failure, status=failure_status, kind=failure_kind):
                raise AuthExpiredUploadError(f'{failure}（退出码 {returncode}）')
            temporary = self._is_retryable_upload_error(failure, status=failure_status, kind=failure_kind)
            exception = RetryableUploadError if temporary else ValueError
            raise exception(f'{failure or "上传进程已中断"}（退出码 {returncode}）')

    def _assemble_with_retry(self, folder, batch, destination=None):
        delays = list(self.excel_retry_delays)
        for attempt in range(len(delays) + 1):
            try:
                return assemble(folder, batch, self.api, destination, image_origins=self.image_origins)
            except OSError as exc:
                locked = isinstance(exc, PermissionError) or getattr(exc, 'winerror', None) in (5, 32, 33)
                if not locked:
                    raise
                if attempt >= len(delays):
                    raise PermissionError(EXCEL_LOCKED_MESSAGE) from exc
                time.sleep(delays[attempt])

    def _start_cleanup(self, ident, folder, batch, raw):
        def work():
            try:
                with Ledger(folder, batch) as ledger:
                    ledger.bind(raw)
                    ledger.cleanup(self.service.root, raw, lambda _: None, lambda: None, lambda _: None,
                                   threading.Lock(), cloud=True)
                with self.service.lock:
                    if ident in self.jobs:
                        self.update(ident, cleanup='done')
            except Exception as exc:
                with self.service.lock:
                    if ident in self.jobs:
                        self.update(ident, cleanup='pending', message='Excel 已生成，本机成品清理待检查：' + str(exc))
            finally:
                with self.service.lock:
                    if self.cleanup_threads.get(ident) is worker:
                        self.cleanup_threads.pop(ident, None)

        with self.service.lock:
            if self.closed or ident in self.cleanup_threads:
                return
            worker = threading.Thread(target=work, daemon=True, name='cloud-clean-' + ident[:8])
            self.cleanup_threads[ident] = worker
            worker.start()

    def _write_workbook(self, ident, folder):
        batch = read_json(folder / 'plan.json')['cloud']
        delivered = dict(confirmed=len(batch['rows']), completeSets=self.jobs[ident]['setCount'],
                         partialSets=0, upload='ready', retryAttempt=0, retryAt=None, message='')
        job = self.jobs[ident]
        if 'groupImageCounts' in job:
            counts = job.get('groupSetCounts', [job['groupSetCount']] * len(job['groupImageCounts']))
            delivered['groupConfirmed'] = [dict(confirmed=total, completeSets=count, partialSets=0)
                                           for total, count in zip(job['groupImageCounts'], counts)]

        def commit_ready(final_workbook, extra_updates):
            with self.service.lock:
                live_job = self.jobs[ident]
                refresh_queue_id = live_job.get('queueId') if live_job.get('refreshContractResults') else None
                qjob = None
                recovered_queue = False
                if refresh_queue_id:
                    qjob = next((j for j in self.service.queue.jobs
                                 if j['id'] == refresh_queue_id and j.get('contract')), None)
                    if qjob and qjob['status'] != 'running' and (qjob['status'] == 'done' or qjob.get('results_write_pending')):
                        import batch_contract
                        manifest_kwargs = dict(
                            assume_upload='ready',
                            assume_workbook=final_workbook,
                            assume_confirmed=len(batch['rows']),
                            assume_message='',
                        )
                        if qjob.get('results_write_pending'):
                            manifest_kwargs['assume_render'] = 'done'
                        try:
                            batch_contract.write_results_manifest(
                                self.service,
                                refresh_queue_id,
                                **manifest_kwargs,
                            )
                        except (OSError, ValueError) as exc:
                            self.update(ident, deliveryStage='manifest', persist=False)
                            snapshot = batch_contract.progress_snapshot(
                                self.service, refresh_queue_id, assume_upload='failed',
                            )
                            if snapshot is not None:
                                jobs = list(self.service.queue.jobs)
                                q_idx = next((i for i, j in enumerate(jobs) if j['id'] == refresh_queue_id), None)
                                if q_idx is not None:
                                    jobs[q_idx] = dict(jobs[q_idx], contract_progress=snapshot)
                                    self.service.queue._commit(jobs)
                            raise PermissionError(f'批次结果清单 results.json 写入失败，请解除占用或核对成品后重试：{exc}') from exc
                        jobs = list(self.service.queue.jobs)
                        q_idx = next((i for i, j in enumerate(jobs) if j['id'] == refresh_queue_id), None)
                        if q_idx is not None:
                            done_progress = dict(
                                rendered_count=qjob['images'],
                                rendered_sets=qjob['count'],
                                failed_count=0,
                                failed_set_count=0,
                                complete_count=qjob['images'],
                                complete_set_count=qjob['count'],
                                confirmed_count=qjob['images'],
                                verified=True,
                            )
                            if 'task_id' in qjob.get('contract_progress', {}):
                                done_progress['task_id'] = qjob['contract_progress']['task_id']
                            updated_qjob = dict(jobs[q_idx], contract_progress=done_progress)
                            if qjob.get('results_write_pending'):
                                updated_qjob.update(status='done', message='')
                                updated_qjob.pop('results_write_pending', None)
                                updated_qjob.pop('results_refresh_required', None)
                                updated_qjob.pop('plan', None)
                                recovered_queue = True
                            jobs[q_idx] = updated_qjob
                            self.service.queue._commit(jobs)
                if refresh_queue_id and (recovered_queue or (qjob and qjob['status'] == 'done')):
                    extra_updates = dict(extra_updates, refreshContractResults=False)
                self.update(ident, **extra_updates, **delivered)

        if batch.get('skip_excel_export'):
            items, _links = receipt_links(folder, batch, self.api, image_origins=self.image_origins)
            raw = json.dumps(dict(exportId=batch['exportId'], items=items), ensure_ascii=False).encode()
            if 'localOutput' in batch:
                commit_ready(None, {'workbookPath': None})
            else:
                commit_ready(None, {'workbookPath': None, 'cleanup': 'pending'})
                self._start_cleanup(ident, folder, batch, raw)
            return
        if 'localOutput' in batch:
            destination = Path(self.jobs[ident]['workbookPath'])
            if Path(batch['localOutput']) not in destination.parents:
                raise ValueError('本批 Excel 的保存位置无效')
            self._assemble_with_retry(folder, batch, destination)
            commit_ready(str(destination), {})
            return
        raw = self._assemble_with_retry(folder, batch)
        commit_ready(str(folder / '产品图片链接.xlsx'), {'cleanup': 'pending'})
        self._start_cleanup(ident, folder, batch, raw)

    def hold(self, ident):
        with self.service.lock:
            timer = self.retry_timers.pop(ident, None)
            if timer:
                timer.cancel()
            if ident in self.waiting:
                self.waiting.remove(ident)
            if self.jobs[ident]['upload'] not in ('ready', 'assembling'):
                self.update(ident, upload='paused', retryAt=None, message='')
            proc = self.process if self.active == ident else None
            if proc is not None and proc.poll() is None:
                try:
                    proc.stdin.write('pause\n')
                    proc.stdin.flush()
                except (BrokenPipeError, OSError, ValueError):
                    pass
                token = id(proc)
                if token not in self._pause_timers:
                    def force_stop(target=proc, key=token):
                        with self.service.lock:
                            if self._pause_timers.get(key) is not kill_timer:
                                return
                            self._pause_timers.pop(key, None)
                            if self.process is target:
                                self.process = None
                        if target.poll() is None:
                            self._terminate_process(target)

                    kill_timer = threading.Timer(self.process_exit_timeout, force_stop)
                    kill_timer.daemon = True
                    self._pause_timers[token] = kill_timer
                    kill_timer.start()

    def stop(self, closing=False):
        with self.service.lock:
            self.closed = closing
            for ident in set(self.waiting) | self.retry_timers.keys() | ({self.active} if self.active else set()):
                self.hold(ident)
            for ident, job in self.jobs.items():
                if job['render'] == 'running' and job['upload'] == 'waiting':
                    self.hold(ident)
            if closing:
                self._flush_dirty()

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
                if job.get('skipExcelExport') or ('workbookPath' in job and job['workbookPath'] is None):
                    raise ValueError('本批已跳过生成 Excel 链接表')
                os.startfile(job.get('workbookPath') or self.root / ident / '产品图片链接.xlsx')
            elif action == 'retry' and job['upload'] in ('failed','interrupted','paused','retrying'):
                if self.active == ident:
                    raise ValueError('正在收尾，请稍后继续')
                timer = self.retry_timers.pop(ident, None)
                if timer:
                    timer.cancel()
                if ident in self._auth_failed_jobs or self._is_auth_error(job.get('message', '')):
                    self._auth_failed_jobs.discard(ident)
                    operator = job.get('operatorId')
                    if operator:
                        self.invalidate_session(operator)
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

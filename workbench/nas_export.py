"""Prepare, deliver and verify NAS exports independently of the local export destination."""
import copy
import errno
import json
import os
import re
import shutil
import tempfile
import threading
import time
import uuid
from contextlib import contextmanager, nullcontext
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import datetime
from pathlib import Path
from string import Formatter

import engine
import nas_protocol as smb
import nas_cleanup
import nas_group
from nas_spool import Ledger
from nas_stream import RenderUploads
from export_naming import NamingConflictError, cloud_sku_name, plan_outputs


class Stopped(Exception):
    pass


class ShareOffline(OSError):
    pass


def connection_lost(error):
    return (isinstance(error, (ShareOffline, ConnectionError, TimeoutError))
            or getattr(error, 'winerror', None) in (53, 54, 58, 59, 64, 67, 121, 1203, 1222, 1231, 1232)
            or getattr(error, 'errno', None) in (errno.ENETDOWN, errno.ENETUNREACH, errno.EHOSTUNREACH))


def admission_date():
    return time.strftime('%Y-%m-%d')


def folder_name(stem, number):
    suffix = '' if number == 1 else f'-{number}'
    # The SMB client counts UTF-16 units, the indexer limits components and the NAS filesystem counts bytes.
    while smb.length(stem + suffix) > 150 or len((stem + suffix).encode('utf-8')) > 255:
        stem = stem[:-1]
    return smb.component(stem.rstrip(' .') + suffix)


def directory_stem(identity):
    if 'archiveDate' in identity:
        product = re.sub(r'[<>:"/\\|?*]', '-', identity['product'])
        return f"{identity['archiveDate']} {product}"
    # A pre-upgrade plan already owns a dated path. Keep that basename even if a conflict occurs tomorrow.
    name = identity['sourceDirectory'].rsplit('/', 1)[-1]
    number = identity.get('directoryNumber', 1)
    return name.removesuffix(f'-{number}') if number > 1 else name


def batch_info(identity):
    fields = ('exportId', 'batchId', 'operatorId', 'product', 'sourceDirectory', 'shareRoot',
              'archiveDate', 'directoryNumber', 'directoryReserved', 'spoolVersion', 'partCount')
    return {key: identity[key] for key in fields if key in identity}


def product_rows(plan, files, *, cloud=False, local_layout=False):
    if 'explicit' in plan:
        return plan['explicit']['rows']
    settings, root = plan['settings'], Path(plan['input'])
    rows = []
    occupied, paths = {}, set()
    sku_rule = settings.get('naming', {}).get('folder', '{name}')
    numbered_skus = any(field == 'index' for _, field, _, _ in Formatter().parse(sku_rule))
    index_offset = 0
    for index, (template_name, scenes) in enumerate(plan['scene_numbers']):
        if 1 not in scenes:
            raise ValueError(f'「{template_name}」请选回首个启用场景作为主图')
        if len(scenes) > 9:
            raise ValueError(f'「{template_name}」每款最多选择 9 个图位')
        flat = plan['flat_plans'] is not None
        naming_settings = settings
        if flat:
            # Only the product rule applies to the SKU. Flat image names have their own plan.
            naming_settings = dict(settings, naming=dict(settings.get('naming', {}), image='{scene:02}'))
        product_plan = plan_outputs(files, len(scenes), naming_settings, engine.safe_name, root,
                                    template_name, index_offset=index_offset,
                                    context='cloud_flat' if (cloud and flat) else None,
                                    sku_mode='dash' if (cloud and local_layout) else None)
        template_skus = set()
        for source, product in product_plan.items():
            raw_sku = cloud_sku_name(product['folder'], sku_mode='dash' if local_layout else 'top', max_len=100)
            sku = smb.component(raw_sku, 100)
            qualifier = ''
            if cloud and len(plan['templates']) > 1 and (local_layout or not numbered_skus):
                qualifier = f'{index+1:02}-{engine.safe_name(template_name)}'
                sku = smb.component(qualifier + '-' + sku, 150)
            template_skus.add(sku.lower())
            names = plan['flat_plans'][index][source]['files'] if flat else product['files']
            for slot, name in enumerate(names, 1):
                relative = name if flat else product['folder'] + '/' + name
                if qualifier and not flat:
                    relative = qualifier + '/' + relative
                smb.segments(relative)
                position = (sku.lower(), slot)
                origin = f'{template_name} / {source}'
                if position in occupied:
                    raise NamingConflictError(f'{sku} 的图位 {slot} 重复：{occupied[position]}、{origin}。'
                                              '需要同时导出时，请将产品命名改为顺序编号。')
                if relative.lower() in paths:
                    raise ValueError('本批 NAS 图片路径重复：' + relative)
                occupied[position] = origin
                paths.add(relative.lower())
                rows.append(dict(template=index, source=source, scene=scenes[slot - 1],
                                 sku=sku, slot=slot, file=relative))
        if numbered_skus and not local_layout:
            index_offset += len(template_skus)
    return rows


def prepare(value, share, plan, files, archive_date=None):
    archive_date = archive_date or admission_date()
    template_names = [Path(t['path']).stem if t.get('path') else t['name'] for t in plan['templates']]
    options = smb.options(value, share, '、'.join(template_names))
    settings = plan['settings']
    root = Path(plan['input'])
    destination = share / 'incoming' / '成品' / options['parentDirectory']
    if ('explicit' in plan and any(path.is_relative_to(destination) for path, _, _ in files)
            or 'explicit' not in plan and destination.is_relative_to(root)):
        raise ValueError('NAS 保存目录必须与印花输入目录分开')
    rows = product_rows(plan, files)
    batch_id = uuid.uuid4().hex
    identity = dict(**options, batchId=batch_id, exportId=uuid.uuid4().hex, shareRoot=str(share),
                    archiveDate=archive_date, directoryNumber=1, directoryReserved=False, spoolVersion=2)
    identity['sourceDirectory'] = options['parentDirectory'] + '/' + folder_name(directory_stem(identity), 1)
    # Calculate the true UTF-8 size including path names, before expensive rendering.
    items = [item_fields(row, '0' * 64) for row in rows]
    for item in items:
        smb.segments(identity['sourceDirectory'] + '/' + item['file'])
    ends = nas_group.partition(identity, items)
    if len(ends) > 1:
        identity.update(partEnds=ends, partCount=len(ends))
    return dict(**identity, rows=rows)


def item_fields(row, digest):
    return {key: row[key] for key in ('file', 'sku', 'slot')} | {'sha256': digest}


def check_inventory(rows, items):
    if not isinstance(items, list) or len(items) != len(rows):
        raise ValueError('本机成品清单与预期图片数量不符')
    for row, item in zip(rows, items):
        checksum = item.get('sha256') if isinstance(item, dict) else None
        if (not isinstance(checksum, str) or not smb.HASH.fullmatch(checksum)
                or type(item.get('slot')) is not int or item != item_fields(row, checksum)):
            raise ValueError('本机成品清单与原任务不一致：' + row['file'])


class NasExports:
    image_writer_limit = 4
    poll_interval = 5
    poll_seconds = 90
    reconnect_interval = 15
    fresh_seconds = 120
    verify_timeout = 90
    verify_interval = 1
    queryable = {'submitting', 'awaiting_result', 'waiting_for_images', 'batch_mismatch', 'invalid_request',
                 'request_conflict', 'verification_failed', 'read_error', 'ready'}

    def __init__(self, service, share=None):
        self.service = service
        self.share = Path(share or os.environ.get('WORKBENCH_NAS_ROOT') or smb.DEFAULT_SHARE)
        self.root = service.root / 'nas-exports'
        self.guards = {}
        self.admission_lock = threading.RLock()
        self.watchers = set()
        self.streams = {}
        self.render_holds = {}
        self.settling = set()
        self.fresh_requests = {}
        self.new_exports = set()
        self.cleanup_threads = {}
        self.cleanup_disk = threading.Semaphore(1)
        self.closed = threading.Event()
        self.image_workers = ThreadPoolExecutor(max_workers=self.image_writer_limit, thread_name_prefix='nas-jpg')
        self.delivery_changed = threading.Condition(service.lock)
        self.pending_uploads = {}  # FIFO insertion order, each value is the next eligible monotonic time.
        self.delivery_thread = None
        self.active_upload = None
        self.upload_control = None
        self.after_stop = 'stopped'
        self.preferences = service._read('nas-preferences.json', {})
        # A queued job still owns its frozen plan. A direct job is recoverable from history.
        for entry in service.history:
            nas = entry.get('nas', {})
            if nas.get('status') == 'settling_upload':
                target = nas.get('pendingUploadAction')
                self._set(nas['exportId'], target if target in ('staged', 'upload_paused', 'stopped') else 'interrupted')
            elif nas.get('status') in ('prepared', 'rendering'):
                ident = nas['exportId']
                if (self.root / ident / 'items.json').is_file():
                    self._set(ident, 'staged', localImageCount=nas['imageCount'], backgroundUpload=True)
                else:
                    self._set(ident, 'interrupted', message='工作台已关闭，可按原编号继续')

    def recover(self):
        for entry in reversed(list(self.service.history)):
            info = entry.get('nas', {})
            ident = info.get('exportId')
            if not ident or info.get('shareRoot') != str(self.share):
                continue
            if info['status'] in ('staged', 'publishing', 'submitting', 'waiting_connection'):
                if (self.root / ident / 'items.json').is_file():
                    self._set(ident, 'staged', backgroundUpload=True)
                    self._schedule(ident)
                else:
                    self._set(ident, 'interrupted', message='本机出图尚未完成，可继续原批次')
            elif info['status'] in ('awaiting_result', 'waiting_for_images', 'read_error'):
                self._watch(ident)
            elif info['status'] == 'ready' and info.get('spoolVersion') == 2:
                self._start_cleanup(ident)

    @property
    def uploading(self):
        with self.service.lock:
            return len(self.pending_uploads) + len(self.settling) + int(self.active_upload is not None)

    def _schedule(self, ident, delay=0):
        with self.delivery_changed:
            if self.closed.is_set() or self.service.shutting_down:
                return
            self.pending_uploads[ident] = time.monotonic() + delay
            if self.delivery_thread is None:
                self.delivery_thread = threading.Thread(target=self._drain_uploads, daemon=True, name='nas-delivery')
                self.delivery_thread.start()
            self.delivery_changed.notify_all()

    def _drain_uploads(self):
        while True:
            with self.delivery_changed:
                if self.closed.is_set() or not self.pending_uploads:
                    self.delivery_thread = None
                    self.delivery_changed.notify_all()
                    return
                now = time.monotonic()
                ident = next((key for key, due in self.pending_uploads.items() if due <= now), None)
                if ident is None:
                    self.delivery_changed.wait(max(0, min(self.pending_uploads.values()) - now))
                    continue
                del self.pending_uploads[ident]
                self.active_upload, self.upload_control, self.after_stop = ident, engine.Control(), 'stopped'
            again = False
            try:
                with self._guard(ident):
                    plan = self._saved_plan(ident)
                    self._deliver(plan['nas'], self.root / ident, self.upload_control)
            except Exception as exc:
                again = connection_lost(exc)
                if not again:
                    with self.service.lock:
                        if self._entry(ident)['nas']['status'] not in ('transfer_failed', 'request_conflict'):
                            self._set(ident, 'transfer_failed', message=str(exc))
            finally:
                with self.delivery_changed:
                    if again and not self.closed.is_set() and not self.upload_control.stop.is_set():
                        self._set(ident, 'waiting_connection', message='本机成品已保留，恢复连接后自动继续')
                        self._schedule(ident, delay=self.reconnect_interval)
                    elif again and self.upload_control.stop.is_set():
                        self._set(ident, self.after_stop)
                    self.active_upload = self.upload_control = None
                    self.delivery_changed.notify_all()

    def control_upload(self, ident, action):
        settle = None
        with self.delivery_changed:
            status = self._entry(ident)['nas']['status']
            if action in ('pause','stop') and status == 'rendering' and ident in self.streams:
                self.render_holds[ident] = 'upload_paused' if action == 'pause' else 'stopped'
                self.streams[ident].finish(wait=False)
                return {'ok': True}
            if action == 'resume' and status == 'upload_paused':
                self._set(ident, 'staged')
                self._schedule(ident)
            elif action in ('pause', 'stop') and status in ('staged', 'publishing', 'waiting_connection') and (ident in self.pending_uploads or ident == self.active_upload):
                target = 'upload_paused' if action == 'pause' else 'stopped'
                if ident == self.active_upload:
                    self.after_stop = target
                    self.upload_control.stop.set()
                else:
                    del self.pending_uploads[ident]
                    if ident in self.streams:
                        self.streams[ident].finish(wait=False)
                        self.settling.add(ident)
                        self._set(ident, 'settling_upload', pendingUploadAction=target)
                        settle = target
                    else:
                        self._set(ident, target)
                self.delivery_changed.notify_all()
            else:
                raise ValueError('本批上传状态已变化，请刷新后再操作')
        if settle:
            self._finish_settling(ident, settle)
        return {'ok': True}

    def _finish_settling(self, ident, target):
        try:
            self._settle(ident)
            self._set(ident, target)
        finally:
            with self.delivery_changed:
                self.settling.discard(ident)
                self.delivery_changed.notify_all()

    def stop_uploads(self, *, closing=False, preserve=False):
        with self.delivery_changed:
            if closing:
                self.closed.set()
            target = 'staged' if closing or preserve else 'stopped'
            for ident, stream in self.streams.items():
                if self._entry(ident)['nas']['status'] == 'rendering':
                    self.render_holds[ident] = target
                stream.finish(wait=False)
            for ident in self.pending_uploads:
                if ident in self.streams:
                    self._set(ident, 'settling_upload', pendingUploadAction=target)
                    self.settling.add(ident)
                    threading.Thread(target=self._finish_settling, args=(ident, target),
                                     name='nas-stop-'+ident[:8], daemon=True).start()
                else:
                    self._set(ident, target)
            self.pending_uploads.clear()
            if self.upload_control:
                self.after_stop = target
                self.upload_control.stop.set()
            self.delivery_changed.notify_all()

    def shutdown(self):
        self.stop_uploads(closing=True)
        thread = self.delivery_thread
        if thread and thread is not threading.current_thread():
            thread.join()
        self.image_workers.shutdown(wait=True)
        with self.delivery_changed:
            self.delivery_changed.wait_for(lambda: not self.settling)
            cleaning = list(self.cleanup_threads.values())
        for active in cleaning:
            if active is not threading.current_thread():
                active.join()

    @contextmanager
    def reserve_for_admission(self, identity):
        if identity is None:
            yield
            return
        identity.update(self.allocate(identity, reserve=True))
        with self.service.lock:
            self.new_exports.add(identity['exportId'])
        try:
            yield
        except Exception:
            # Roll back only our freshly created empty folder when the job never became durable.
            with self.service.lock:
                ident = identity['exportId']
                saved = (any(j.get('exportId') == ident for j in self.service.queue.jobs)
                         or any(h.get('nas', {}).get('exportId') == ident for h in self.service.history))
            if identity['directoryReserved'] and not saved:
                try:
                    smb.child(self.share, 'incoming/成品/' + identity['sourceDirectory']).rmdir()
                except (ValueError, OSError):
                    pass  # A changed or nonempty directory belongs to its current occupants.
            raise

    def allocate(self, identity, *, reserve, required=False, first=1):
        """Preview without writing, or reserve one whole directory with an exclusive mkdir on the share."""
        # Callers serialize admissions so offline jobs on this workstation also get separate proposals.
        with self.service.lock:
            claims = [h['nas'] for h in self.service.history if h.get('nas')]
            claims.extend(j['plan']['nas'] for j in self.service.queue.jobs if j.get('plan', {}).get('nas'))
            occupied = {n['sourceDirectory'].casefold() for n in claims
                        if n['exportId'] != identity['exportId'] and n['shareRoot'] == identity['shareRoot']
                        and (not required or n.get('directoryReserved', True))}
        parent = identity['sourceDirectory'].rsplit('/', 1)[0]
        online = False
        try:
            root = smb.child(self.share, 'incoming/成品')
            if not root.is_dir():
                raise FileNotFoundError('无法访问 NAS 成品区')
            parent = smb.stored_spelling(root, parent)
            parent_path = smb.child(root, parent)
            if reserve:
                parent_path.mkdir(parents=True, exist_ok=True)
            online = True
        except OSError:
            if required:
                raise
        number = first
        stem = directory_stem(identity)
        while True:
            name = folder_name(stem, number)
            relative = parent + '/' + name
            if relative.casefold() in occupied:
                number += 1
                continue
            proposal = dict(sourceDirectory=relative, directoryNumber=number, directoryReserved=False)
            if not online:
                return proposal
            target = smb.filesystem_path(parent_path / name)
            try:
                if reserve:
                    # Existing folders (even empty), junctions and files all consume their names.
                    target.mkdir()
                    return proposal | {'directoryReserved': True}
                if not os.path.lexists(target):
                    return proposal
            except FileExistsError:
                pass
            except OSError:
                if required:
                    raise
                return proposal
            number += 1

    def locations(self):
        products = smb.child(self.share, 'incoming/成品')
        operators = []
        for directory in sorted(products.iterdir()):
            try:
                operator = smb.component(directory.name.lower(), 64)
            except ValueError:
                continue
            if directory.is_dir() and not directory.is_junction() and not directory.is_symlink():
                operators.append(dict(operatorId=operator, directory=directory.name))
        return dict(productsRoot=str(products), operators=operators, preferences=copy.deepcopy(self.preferences))

    def remember(self, identity):
        values = dict(self.preferences)
        values.update({key: identity[key] for key in ('operatorId', 'product', 'parentDirectory')})
        self.service.save('nas-preferences.json', values)
        self.preferences = values

    def _entry(self, ident):
        for entry in self.service.history:
            if entry.get('kind') == 'nas_batch' and entry['nas']['exportId'] == ident:
                return entry
        raise ValueError('这个 NAS 批次不在本机记录中')

    def _guard(self, ident):
        with self.service.lock:
            self._entry(ident)
            return self.guards.setdefault(ident, threading.RLock())

    def register(self, plan, queue_id=None):
        nas = plan['nas']
        ident = nas['exportId']
        folder = self.root / ident
        with self.service.lock:
            if any(h.get('nas', {}).get('exportId') == ident for h in self.service.history):
                return
            folder.mkdir(parents=True, exist_ok=True)
            engine.write_json(folder / 'plan.json', plan)
            public = batch_info(nas)
            if nas.get('spoolVersion') == 2:
                public.update(cleanupStatus='pending', cleanedCount=0)
            public.update(status='prepared', imageCount=len(nas['rows']), localImageCount=0, writtenImageCount=0,
                          skuCount=len({r['sku'] for r in nas['rows']}))
            entry = dict(kind='nas_batch', path=str(folder), input=plan['input'],
                         output=str(self.share / 'incoming' / '成品' / nas['sourceDirectory']), queue_id=queue_id,
                         name=nas['product'], created_at=time.strftime('%Y-%m-%d %H:%M:%S'),
                         template_ids=[t['id'] for t in plan['templates']], status='待处理', nas=public,
                         counts={'success': 0, 'failed': 0})
            if 'explicit' in plan:
                entry['contract_batch_id'] = plan['explicit']['batch_id']
            history = [entry, *self.service.history]
            self.service.save('history.json', history)
            self.service.history = history

    def _set(self, ident, status, *, counts=None, **fields):
        with self.service.lock:
            entry = self._entry(ident)
            nas = {k: v for k, v in entry['nas'].items() if k not in
                   ('message', 'workbook', 'workbookSha256', 'missingCount', 'mismatchedCount',
                    'acceptedManifestSha256', 'pollTimedOut', 'verifiedAt', 'pendingUploadAction')}
            if status in ('awaiting_result', 'waiting_for_images', 'read_error') and entry['nas'].get('pollTimedOut'):
                nas['pollTimedOut'] = True
            nas.update(fields, status=status)
            if status == 'ready':
                nas.setdefault('excelReadyAt', time.time())
            label = {'prepared': '待套图', 'rendering': '运行中', 'render_incomplete': '套图未完成', 'stopped': '已停止',
                     'staged': '本机已生成，待上传', 'waiting_connection': '等待连接 NAS', 'upload_paused': '上传已暂停',
                     'publishing': '写入 NAS', 'settling_upload': '正在完成已开始的写入', 'transfer_failed': '交付待重试', 'ready': '已完成',
                     'verification_failed': '结果校验失败', 'invalid_request': '请求无效',
                     'request_conflict': '请求冲突', 'batch_mismatch': '成品不匹配',
                     'interrupted': '处理中断'}.get(status, '等待 NAS Excel')
            updated = dict(entry, nas=nas, status=label, counts=entry['counts'] if counts is None else counts,
                           output=str(Path(nas['shareRoot']) / 'incoming' / '成品' / nas['sourceDirectory']))
            if updated != entry:
                history = [updated if h is entry else h for h in self.service.history]
                self.service.save('history.json', history)
                self.service.history = history
            return dict(nas)

    def _details(self, ident, **fields):
        with self.service.lock:
            entry = self._entry(ident)
            nas = dict(entry['nas'], **fields)
            if nas != entry['nas']:
                updated = dict(entry, nas=nas, output=str(self.share/'incoming/成品'/nas['sourceDirectory']))
                history = [updated if h is entry else h for h in self.service.history]
                self.service.save('history.json', history)
                self.service.history = history
            return dict(nas)

    def _start_cleanup(self, ident):
        with self.service.lock:
            info = self._entry(ident)['nas']
            if (self.closed.is_set() or ident in self.cleanup_threads or info.get('spoolVersion') != 2
                    or info.get('cleanupStatus') in ('cleaned', 'blocked') or not info.get('excelReadyAt')):
                return
            def work():
                try:
                    nas_cleanup.perform(self, ident)
                except InterruptedError as exc:
                    self._details(ident, cleanupStatus='interrupted', cleanupMessage=str(exc))
                except Exception as exc:
                    self._details(ident, cleanupStatus='blocked', cleanupMessage=str(exc))
                finally:
                    with self.service.lock:
                        self.cleanup_threads.pop(ident, None)
            worker = threading.Thread(target=work, name='nas-clean-'+ident[:8], daemon=True)
            self.cleanup_threads[ident] = worker
            worker.start()

    def retry_cleanup(self, ident):
        with self.service.lock:
            info = self._entry(ident)['nas']
            if info.get('spoolVersion') != 2 or not info.get('excelReadyAt'):
                raise ValueError('本批尚无可复核的 Excel')
            if ident not in self.cleanup_threads and info.get('cleanupStatus') != 'cleaned':
                self.fresh_requests.pop(ident, None)
                self._details(ident, cleanupStatus='pending', cleanupMessage='')
                self._start_cleanup(ident)
            return {'ok': True, 'exportId': ident}

    def _metrics(self, ident, **fields):
        with self.service.lock:
            info = self._entry(ident)['nas']
            for name in ('localImageCount', 'writtenImageCount'):
                if name in fields:
                    fields[name] = max(fields[name], info.get(name, 0))
            self._details(ident, **fields)

    def _saved_plan(self, ident):
        with self.service.lock:
            entry = self._entry(ident)
            plan = json.loads((Path(entry['path']) / 'plan.json').read_bytes())
            if any(plan['nas'].get(k) != entry['nas'][k] for k in ('exportId', 'batchId', 'operatorId', 'product', 'shareRoot')):
                raise ValueError('本机任务计划和批次身份不一致')
            return plan

    def retry(self, ident):
        service = self.service
        with service.lock:
            info = self._entry(ident)
            if self.closed.is_set() or service.shutting_down:
                raise ValueError('工作台正在关闭')
            if info['nas'].get('spoolVersion') == 2 and info['nas'].get('excelReadyAt'):
                return self.retry_cleanup(ident)
            if ident == self.active_upload or ident in self.settling:
                return {'ok': True, 'exportId':ident}
            if ident in self.pending_uploads or (info.get('queue_id') and (self.root / ident / 'items.json').is_file()):
                self._set(ident, 'staged', backgroundUpload=True)
                self._schedule(ident)
                return {'ok': True, 'exportId':ident}
            service.idle_required()
            plan = self._saved_plan(ident)
            return service.start('batch', lambda: self.run(plan), nas_id=ident) | {'exportId': ident}

    def _checkpoint(self, control=None):
        control = control or self.service.control
        while control.paused.is_set() and not control.stop.is_set() and not self.closed.is_set():
            control.stop.wait(.1)
        if control.stop.is_set() or self.closed.is_set():
            raise Stopped()

    def _render(self, plan, folder, stream=None, ledger=None, *, cloud=False):
        service = self.service
        nas = plan['cloud' if cloud else 'nas']
        staged = folder / 'images'
        staged.mkdir(exist_ok=True)
        source = Path(plan['input'])
        files = [(source / name, size, stamp) for name, size, stamp in plan['files']]
        explicit = plan.get('explicit')
        if explicit:
            from batch_contract import render_options, template_files
        # The private spool has stable short names. Only the public paths follow the selected naming rules.
        by_template = [{} for _ in plan['templates']]
        for number, row in enumerate(nas['rows'], 1):
            by_template[row['template']].setdefault(row['source'], {'files': []})['files'].append(f'{number}.jpg')
        hashes = {}
        counts = dict(success=0, failed=0)
        done = 0
        total_products = sum(map(len, explicit['products'])) if explicit else len(files) * len(plan['templates'])
        for index, template in enumerate(plan['templates']):
            self._checkpoint()
            service.close()
            state_dir = folder / f'state-{index + 1}'
            manifest = service.batch_manifest(template, service.saved_manifest_hash(state_dir))
            state_dir.mkdir(exist_ok=True)
            names = by_template[index]
            selected_files = template_files(plan, index) if explicit else files

            def progress(n, total, name, status, dest):
                service.update(progress=done + n, total=total_products,
                               message=f'{template["name"]} · {name} · {status}')

            def complete_product(key, record, *, reused=False):
                entries = ledger.product(record, names[key]['files'], nas['rows'], reused=reused)
                stream.product(entries)

            with service.cache.use(manifest):
                explicit_arguments = ({'explicit_output': render_options(service, plan, index, lambda: staged, staged=True)}
                                      if explicit else {})
                _, state = engine.batch(manifest, source, state_dir, plan['settings'],
                                        resume=state_dir if (state_dir / '运行状态.json').is_file() else None,
                                        control=service.control, progress=progress,
                                        flat_output=dict(root=staged, files=selected_files, plans=names), **explicit_arguments,
                                        **({'on_product': complete_product} if stream is not None else {}))
            done += len(selected_files)
            records = state['records']
            counts['success'] += sum(record['status'] == '成功' for record in records.values())
            counts['failed'] += sum(record['status'] == '失败' for record in records.values())
            written = sum(len(record['outputs']) for record in records.values() if record['status'] == '成功')
            if not cloud:
                self._set(nas['exportId'], 'rendering', counts=counts.copy(), localImageCount=len(hashes) + written)
            self._checkpoint()
            failed = [key for key in names if records.get(key, {}).get('status') != '成功']
            if failed:
                first = failed[0]
                raise ValueError(f'{len(failed)} 套未完成，{first}：' + records.get(first, {}).get('error', '缺少记录'))
            if state['status'] != '已完成' or records.keys() != names.keys():
                raise ValueError('套图记录与本批素材不一致')
            for key, expected in names.items():
                record = records[key]
                if record['outputs'] != expected['files'] or record['count'] != len(expected['files']):
                    raise ValueError('实际出图与本批计划不一致：' + key)
                for name in record['outputs']:
                    if not 0 < record['sizes'][name] <= smb.MAX_IMAGE:
                        raise ValueError('NAS 单张 JPG 须在 25 MiB 以内：' + key)
                    hashes[name] = record['sha256'][name]
        items = [item_fields(row, hashes[f'{i}.jpg']) for i, row in enumerate(nas['rows'], 1)]
        engine.write_json(folder / 'items.json', items)
        return items

    def _copy_images(self, identity, folder, items, control, confirmed=None):
        ident = identity['exportId']
        destination = smb.child(self.share, 'incoming/成品/' + identity['sourceDirectory'])
        reserved = identity.get('directoryReserved') is True
        pending = set()
        confirmed = confirmed or {}
        if any(not 0 <= i < len(items) or items[i]['sha256'] != value[0] for i,value in confirmed.items()):
            raise ValueError('已上传的逐套记录与封存清单不符')
        next_index, completed = 0, len(confirmed)
        last_write = max((stamp for _,stamp in confirmed.values()), default=None)
        last_saved = time.monotonic()
        failure = None

        def copy_one(index, item):
            if control.stop.is_set() or self.closed.is_set():
                raise Stopped()
            source = folder / 'images' / f'{index + 1}.jpg'
            target = smb.child(destination, item['file'])
            smb.publish_jpeg(target, source, item['sha256'], reserved=reserved)
            return time.time()

        def record_progress():
            self._set(ident, 'publishing', writtenImageCount=completed, lastImageWrittenAt=last_write)

        try:
            while pending or next_index < len(items):
                if not pending:
                    self._checkpoint(control)
                    if failure is not None:
                        break
                while (failure is None and len(pending) < self.image_writer_limit and next_index < len(items)
                       and not control.paused.is_set() and not control.stop.is_set() and not self.closed.is_set()):
                    if next_index not in confirmed:
                        pending.add(self.image_workers.submit(copy_one, next_index, items[next_index]))
                    next_index += 1
                if not pending:
                    continue
                finished, pending = wait(pending, return_when=FIRST_COMPLETED)
                for future in finished:
                    if future.cancelled():
                        continue
                    try:
                        timestamp = future.result()
                        completed += 1
                        last_write = max(last_write or 0, timestamp)
                    except Exception as exc:
                        if failure is None or isinstance(failure, smb.DestinationConflict):
                            failure = exc
                if failure is not None or control.stop.is_set():
                    for future in pending:
                        future.cancel()
                if time.monotonic() - last_saved >= .5:
                    record_progress()
                    last_saved = time.monotonic()
            self._checkpoint(control)
            if failure is not None:
                raise failure
            if completed != len(items):
                raise ValueError('本批仍有成品尚未写入 NAS')
        finally:
            # A status-save error can interrupt the coordinator too. Settle all issued writes
            # before the caller can change directory, retry this batch or seal its request.
            for future in pending:
                future.cancel()
            for future in pending:
                if not future.cancelled():
                    try:
                        timestamp = future.result()
                        completed += 1
                        last_write = max(last_write or 0, timestamp)
                    except Exception:
                        pass
            record_progress()

    def run(self, plan):
        nas = plan['nas']
        ident = nas['exportId']
        control = self.service.control
        queue_id = self.service.task.get('queue_id')
        self.register(plan, queue_id)
        folder = self.root / ident
        with self._guard(ident):
            stream = None
            try:
                if not (folder / 'items.json').is_file():
                    info = self._set(ident, 'rendering', writtenImageCount=0)
                    (folder / 'images').mkdir(exist_ok=True)
                    if nas.get('spoolVersion') == 2:
                        stream = RenderUploads(self, dict(nas) | batch_info(info), folder, control)
                        with self.service.lock:
                            self.streams[ident] = stream
                    with Ledger(folder, nas, create=True) if stream else nullcontext() as ledger:
                        self._render(plan, folder, stream, ledger)
                self._checkpoint(control)
            except Stopped:
                self._settle(ident)
                with self.service.lock:
                    holding = self.render_holds.pop(ident, None)
                if (self.closed.is_set() or holding == 'staged') and (folder / 'items.json').is_file():
                    self._set(ident, 'staged', localImageCount=len(nas['rows']), backgroundUpload=True)
                else:
                    self._set(ident, 'stopped')
                return
            except Exception as exc:
                self._settle(ident)
                self._set(ident, 'render_incomplete', message=str(exc))
                raise
            if stream:
                stream.finish(wait=False)
            with self.service.lock:
                holding = self.render_holds.pop(ident, None)
                products = sum(map(len, plan['explicit']['products'])) if 'explicit' in plan else len(plan['files']) * len(plan['templates'])
                self._set(ident, 'staged', localImageCount=len(nas['rows']), backgroundUpload=bool(queue_id or holding),
                          counts=dict(success=products, failed=0))
                if queue_id and holding is None:
                    self._schedule(ident)
                    return
            if holding:
                self._settle(ident)
                self._set(ident, holding)
                return
            self._deliver(nas, folder, control)

    def _settle(self, ident):
        with self.service.lock:
            stream = self.streams.pop(ident, None)
        if stream is None:
            return None, {}, None
        directory, files, error = stream.finish(wait=True)
        if files:
            self._metrics(ident, writtenImageCount=len(files), firstImageWrittenAt=stream.first_written,
                          lastImageWrittenAt=stream.last_written)
        return directory, files, error

    def _deliver(self, nas, folder, control):
        ident = nas['exportId']
        phase = 'transfer_failed'
        def checkpoint():
            self._checkpoint(control)
        try:
            early_dir, early_files, early_error = self._settle(ident)
            checkpoint()
            if nas['shareRoot'] != str(self.share):
                raise ValueError('NAS 共享根目录已改变，请恢复原配置后重试')
            items = json.loads((folder / 'items.json').read_bytes())
            check_inventory(nas['rows'], items)
            info = self._set(ident, 'publishing', writtenImageCount=len(early_files),
                             lastImageWrittenAt=max((stamp for _,stamp in early_files.values()), default=None))
            identity = dict(nas) | batch_info(info)
            seal = folder / 'manifest.json'
            raw = seal.read_bytes() if seal.is_file() else None
            pinned = info.get('manifestSha256')
            if raw is not None or pinned:
                original = nas_group.seal_bytes(identity, items)
                if (raw is not None and raw != original) or (pinned and smb.digest(original) != pinned):
                    raise ValueError('本机封存清单校验失败')
                if raw is None:
                    smb.publish(seal, pinned, lambda out: out.write(original), checkpoint)
                    raw = original
            if not smb.child(self.share, 'incoming/成品').is_dir() or not smb.child(self.share, 'incoming/导出请求').is_dir():
                raise ShareOffline('无法访问 NAS 成品区或请求区，请检查共享连接和 Windows 账号')
            if raw is None and identity.get('directoryReserved') is False:
                with self.admission_lock:
                    assigned = self.allocate(identity, reserve=True, required=True, first=identity['directoryNumber'])
                    identity.update(assigned)
                    self._set(ident, 'publishing', **assigned)
            elif raw is None and 'archiveDate' not in identity:
                stored = smb.stored_spelling(smb.child(self.share, 'incoming/成品'), identity['sourceDirectory'])
                if stored != identity['sourceDirectory']:
                    identity['sourceDirectory'] = stored
                    self._set(ident, 'publishing', sourceDirectory=stored)
            while True:
                try:
                    if early_error is not None:
                        error, early_error = early_error, None
                        raise error
                    self._copy_images(identity, folder, items, control,
                                      early_files if early_dir == identity['sourceDirectory'] else None)
                    break
                except smb.DestinationConflict:
                    checkpoint()
                    if raw is not None:
                        raise
                    with self.admission_lock:
                        assigned = self.allocate(identity, reserve=True, required=True, first=identity.get('directoryNumber', 1) + 1)
                        identity.update(assigned)
                        self._set(ident, 'publishing', writtenImageCount=0, lastImageWrittenAt=None, **assigned)
            checkpoint()
            if raw is None:
                raw = nas_group.seal_bytes(identity, items)
                smb.publish(seal, smb.digest(raw), lambda out: out.write(raw), checkpoint)
            checksum = smb.digest(raw)
            if nas.get('spoolVersion') == 2:
                with Ledger(folder, nas) as ledger:
                    ledger.bind(raw)
            with self.service.lock:
                new_attempt = ident in self.new_exports and not pinned and not info.get('excelReadyAt')
                self.new_exports.discard(ident)
            self._set(ident, 'submitting', manifestSha256=checksum)
            try:
                before = time.monotonic()
                created = self._submit_requests(identity, raw, checkpoint)
                with self.service.lock:
                    self.fresh_requests.pop(ident, None)
                    if nas.get('spoolVersion') == 2 and new_attempt and created is True:
                        self.fresh_requests[ident] = (checksum, before)
            except smb.DestinationConflict as exc:
                phase = 'request_conflict'
                raise ValueError('同一导出编号已存在不同的请求，请新建批次') from exc
            self._set(ident, 'awaiting_result')
            with self.service.lock:
                if self.service.control is control:
                    self.service.update(results=[str(self.share / 'incoming/成品' / identity['sourceDirectory'])])
        except Stopped:
            with self.service.lock:
                state = self.after_stop if self.active_upload == ident else ('staged' if self.closed.is_set() else 'stopped')
                self._set(ident, state)
            return
        except Exception as exc:
            self._set(ident, phase, message=str(exc))
            raise
        self._watch(ident)

    def _submit_requests(self, identity, raw, checkpoint):
        all_new = True
        for number, part in enumerate(nas_group.requests(raw), 1):
            target = nas_group.part_identity(identity, number) if identity.get('partEnds') else identity
            request = smb.child(self.share, f"incoming/导出请求/{target['operatorId']}/{target['exportId']}.json")
            created = smb.publish(request, smb.digest(part), lambda out: out.write(part), checkpoint)
            all_new = all_new and created is True
        return all_new

    def _receipt(self, info, raw, *, include_items=False):
        if info.get('partCount', 1) <= 1:
            return smb.inspect_result(self.share, raw, include_items=include_items)
        detail = nas_group.result(self.share, raw, self.root / info['exportId'],
                                  info.get('workbookSha256'), info.get('partsSha256'))
        if not include_items:
            detail.pop('items', None)
        return detail

    def _check(self, ident, *, include_items=False):
        with self.service.lock:
            info = dict(self._entry(ident)['nas'])
        if info['status'] not in self.queryable:
            return info
        if info['shareRoot'] != str(self.share):
            return self._set(ident, 'read_error', message='NAS 共享根目录已改变，请恢复原配置')
        seal = self.root / ident / 'manifest.json'
        try:
            if not seal.is_file():
                raise ValueError('本机封存清单不存在，无法核对本批结果')
            raw = seal.read_bytes()
            if smb.digest(raw) != info.get('manifestSha256'):
                raise ValueError('本机封存清单校验失败')
            detail = self._receipt(info, raw, include_items=include_items)
        except FileNotFoundError:
            if info['status'] == 'request_conflict':
                return info
            detail = dict(status='awaiting_result')
        except OSError as exc:
            detail = dict(status='read_error', message=str(exc))
        except (ValueError, TypeError, KeyError) as exc:
            detail = dict(status='verification_failed', message=str(exc))
        fields = dict(detail)
        fields.pop('items', None)
        status = fields.pop('status')
        for name in ('missing', 'mismatched'):
            if name in fields:
                fields[name + 'Count'] = len(fields.pop(name))
        latest = self._set(ident, status, **fields) | detail
        if status == 'ready' and latest.get('spoolVersion') == 2:
            self._start_cleanup(ident)
        return latest

    def status(self, ident, *, include_items=False):
        # A status poll must never wait behind a large render or an SMB upload.
        with self.service.lock:
            if not any(h.get('nas', {}).get('exportId') == ident for h in self.service.history):
                for job in self.service.queue.jobs:
                    if job.get('exportId') == ident and 'plan' in job:
                        return batch_info(job['plan']['nas']) | {'status': 'queued' if job['status'] == 'pending' else job['status']}
        guard = self._guard(ident)
        if not guard.acquire(blocking=False):
            with self.service.lock:
                if self.active_upload == ident or self.service.control is not None and self.service.task.get('nasExportId') == ident:
                    return dict(self._entry(ident)['nas'])
            # Another result reader is checking the workbook. A manual refresh must observe
            # the latest receipt, even when it arrived during the background poll.
            with guard:
                return self._check(ident, include_items=include_items)
        try:
            return self._check(ident, include_items=include_items)
        finally:
            guard.release()

    def open_workbook(self, ident):
        with self._guard(ident):
            info = self._check(ident)
            if info['status'] != 'ready':
                raise ValueError(info.get('message') or '本批 Excel 尚未通过校验')
            os.startfile(info['workbook'])
            return {'ok': True}

    def save_workbook(self, ident, choose_target):
        with self._guard(ident):
            info = self._check(ident, include_items=True)
            if info['status'] != 'ready':
                raise ValueError(info.get('message') or '本批 Excel 尚未通过校验')
            with self.service.lock:
                created = self._entry(ident).get('created_at')
            timestamp = (datetime.fromisoformat(created).strftime('%Y-%m-%d_%H-%M-%S') if created
                         else info.get('archiveDate') or admission_date())
            count = len({item['sku'] for item in info['items']})
            name = f"{timestamp} {engine.safe_name(info['product'])} {count}套.xlsx"
        target = choose_target(name)
        if not target:
            return {'ok': True, 'cancelled': True}
        target = Path(target).resolve()
        source = Path(info['workbook'])
        if target.suffix.lower() != '.xlsx':
            raise ValueError('请选择 .xlsx 文件作为导出位置')
        if target.is_relative_to(self.root.resolve()) or target.is_relative_to((self.share/'results').resolve()):
            raise ValueError('请选择其他导出位置，批次原始 Excel 由工作台管理')
        with source.open('rb') as workbook, tempfile.NamedTemporaryFile(
                dir=target.parent, suffix='.part', delete=False) as output:
            staged = Path(output.name)
            try:
                shutil.copyfileobj(workbook, output)
                output.close()
                if smb.file_hash(staged) != info['workbookSha256']:
                    raise ValueError('本批 Excel 在导出期间发生变化，请重新核对后导出')
                os.replace(staged, target)
            finally:
                output.close()
                staged.unlink(missing_ok=True)
        return {'ok': True, 'path': str(target)}

    def open_directory(self, ident):
        with self.service.lock:
            info = dict(self._entry(ident)['nas'])
        if info['shareRoot'] != str(self.share):
            raise ValueError('NAS 共享根目录已改变，请恢复原配置')
        folder = smb.child(self.share, 'incoming/成品/' + info['sourceDirectory'])
        if not folder.is_dir():
            raise ValueError('本批 NAS 成品目录尚不可用')
        os.startfile(str(folder))
        return {'ok': True}

    def _watch(self, ident):
        with self.service.lock:
            if ident in self.watchers or self.closed.is_set():
                return
            self.watchers.add(ident)

        def poll():
            deadline = time.monotonic() + self.poll_seconds
            interval = self.poll_interval
            try:
                while not self.closed.wait(interval):
                    with self._guard(ident):
                        info = self._check(ident)
                        if info['status'] not in ('awaiting_result', 'waiting_for_images', 'read_error'):
                            return
                        if time.monotonic() >= deadline:
                            feedback = {k: info[k] for k in ('message', 'missingCount', 'mismatchedCount') if k in info}
                            self._set(ident, info['status'], pollTimedOut=True, **feedback)
                            interval = max(self.poll_interval, 30)
            finally:
                with self.service.lock:
                    self.watchers.discard(ident)
        threading.Thread(target=poll, daemon=True, name='nas-excel-' + ident[:8]).start()

"""Local workbench service. A single renderer serves previews, batches and queued jobs."""
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
import copy
import gc
import hashlib
import json
import os
import re
import threading
import time
import uuid
from contextlib import suppress
from pathlib import Path
from string import Formatter
from PIL import Image

import engine
import rust_engine
import catalog
import compatibility
import artwork_adjust_service
import batch_delete
import batch_recovery
import nas_export
from artwork_sources import (
    DEFAULT_JUNK_DIR_KEYWORDS, DirectoryScanCache, THUMB_CACHE_MAX_BYTES,
    THUMB_CACHE_MAX_ITEMS, cached_thumbnail, discover_cached, fast_is_dir,
    fast_relative_posix, fast_resolved_str, fast_signature,
    peek_cached_thumbnail, prune_thumbnail_cache,
    signature as artwork_signature, source_key, thumbnail_cache_key,
)
from cloud_export import CloudExports
from cache import DiskCache
from parallel_batch import _is_remote_path
from preview_session import PreviewSession, file_identity
from task_queue import TaskQueue

PREFERENCES_VERSION = 4
FLAT_BATCH_METADATA = '.套图批次'
THUMB_WORKERS = 8
THUMB_PRUNE_INTERVAL = 64
THUMB_REGISTRY_MAX = 20000
THUMB_META_CACHE_MAX = 10000
TEMPLATE_PROBE_TTL = 30.0
_HEX_KEY_RE = re.compile(r'^[0-9a-f]{64}$')
DEFAULT_PLACEMENT = {'fit': 'auto', 'orientation': 'original', 'rotation': 0,
                     'input_layout': 'flat', 'input_exclude': []}


class _StaleThumbnailError(Exception):
    pass


class ArtworkThumbnailManager:
    """Concurrent artwork thumbnail loader with epoch cancellation, in-memory index, and 6000-item LRU cache."""

    def __init__(self, cache_dir, *, workers=THUMB_WORKERS,
                 max_items=THUMB_CACHE_MAX_ITEMS, max_bytes=THUMB_CACHE_MAX_BYTES):
        self.cache_dir = Path(cache_dir)
        self.workers = max(1, int(workers))
        self.max_items = max(1, int(max_items))
        self.max_bytes = max(1, int(max_bytes))
        self._lock = threading.Lock()
        self._epoch = 0
        self._registry = OrderedDict()
        self._inflight = {}
        self._meta_cache = OrderedDict()
        self._pool = None
        self._writes_since_prune = 0
        self._pruning = False

    @property
    def current_epoch(self):
        with self._lock:
            return self._epoch

    def next_epoch(self):
        with self._lock:
            self._epoch += 1
            return self._epoch

    def _get_pool(self):
        with self._lock:
            if self._pool is None:
                self._pool = ThreadPoolExecutor(max_workers=self.workers, thread_name_prefix='artwork-thumb')
            return self._pool

    def shutdown(self, wait=False):
        with self._lock:
            self._epoch += 1
            pool, self._pool = self._pool, None
        if pool is not None:
            pool.shutdown(wait=wait, cancel_futures=True)

    def _remember_meta(self, key, target, width, height, has_alpha):
        try:
            st = target.stat()
            entry = (st.st_size, st.st_mtime_ns, width, height, has_alpha)
        except OSError:
            return
        with self._lock:
            self._meta_cache[key] = entry
            self._meta_cache.move_to_end(key)
            while len(self._meta_cache) > THUMB_META_CACHE_MAX:
                self._meta_cache.popitem(last=False)

    def lookup_cached(self, key):
        """Return (width, height, has_alpha) if a valid local thumbnail exists; zero SMB RPCs."""
        target = self.cache_dir / (key + '.png')
        try:
            st = target.stat()
        except OSError:
            with self._lock:
                self._meta_cache.pop(key, None)
            return None
        with self._lock:
            cached = self._meta_cache.get(key)
            if cached is not None and cached[0] == st.st_size and cached[1] == st.st_mtime_ns:
                self._meta_cache.move_to_end(key)
                width, height, has_alpha = cached[2], cached[3], cached[4]
                hit = (width, height, has_alpha)
            else:
                hit = None
        if hit is not None:
            if (time.time() - st.st_mtime) >= 300.0:
                with suppress(OSError):
                    os.utime(target, None)
                    new_st = target.stat()
                    with self._lock:
                        self._meta_cache[key] = (new_st.st_size, new_st.st_mtime_ns, *hit)
            return hit
        parsed = peek_cached_thumbnail(target, touch_interval=300.0)
        if parsed is None:
            with self._lock:
                self._meta_cache.pop(key, None)
            return None
        self._remember_meta(key, target, *parsed)
        return parsed

    def register_pending(self, key, path, resolved, sig, epoch):
        with self._lock:
            existing = self._registry.get(key)
            if existing is not None and existing.get('epoch', 0) > epoch:
                return
            self._registry[key] = {
                'path': path,
                'resolved': resolved,
                'sig': sig,
                'epoch': epoch,
            }
            self._registry.move_to_end(key)
            while len(self._registry) > THUMB_REGISTRY_MAX:
                self._registry.popitem(last=False)

    def _maybe_schedule_prune(self):
        should_prune = False
        with self._lock:
            self._writes_since_prune += 1
            if self._writes_since_prune >= THUMB_PRUNE_INTERVAL and not self._pruning:
                self._writes_since_prune = 0
                self._pruning = True
                should_prune = True
        if should_prune:
            def _run():
                try:
                    prune_thumbnail_cache(self.cache_dir, max_items=self.max_items, max_bytes=self.max_bytes)
                finally:
                    with self._lock:
                        self._pruning = False
            threading.Thread(target=_run, daemon=True, name='artwork-thumb-prune').start()

    def prune(self):
        return prune_thumbnail_cache(self.cache_dir, max_items=self.max_items, max_bytes=self.max_bytes)

    def _generate_one(self, key, spec, task_epoch, *, abort_on_stale):
        if abort_on_stale and task_epoch is not None and task_epoch < self.current_epoch:
            raise _StaleThumbnailError()
        hit = self.lookup_cached(key)
        if hit is not None:
            return self.cache_dir / (key + '.png'), *hit
        self.cache_dir.mkdir(exist_ok=True)
        target, width, height, has_alpha = cached_thumbnail(
            spec['path'], self.cache_dir, spec['resolved'], sig=spec['sig'],
        )
        self._remember_meta(key, target, width, height, has_alpha)
        self._maybe_schedule_prune()
        return target, width, height, has_alpha

    def _submit(self, key, spec, task_epoch, *, abort_on_stale):
        pool = self._get_pool()
        with self._lock:
            existing = self._inflight.get(key)
            if existing is not None:
                existing_fut, existing_epoch, existing_abort = existing
                if not existing_fut.done() and (not existing_abort or existing_epoch is None or existing_epoch >= self._epoch):
                    return existing_fut
            fut = pool.submit(self._generate_one, key, spec, task_epoch, abort_on_stale=abort_on_stale)
            self._inflight[key] = (fut, task_epoch, abort_on_stale)

        def _cleanup(done_fut):
            with self._lock:
                cur = self._inflight.get(key)
                if cur is not None and cur[0] is done_fut:
                    self._inflight.pop(key, None)

        fut.add_done_callback(_cleanup)
        return fut

    def schedule_prefetch(self, keys, epoch):
        if not keys:
            return
        for key in keys:
            if epoch < self.current_epoch:
                break
            with self._lock:
                spec = self._registry.get(key)
            if spec is None:
                continue
            self._submit(key, spec, epoch, abort_on_stale=True)

    def get_thumbnail_bytes(self, key, *, epoch=None):
        """Serve thumbnail PNG bytes on demand; returns (bytes_or_None, http_status)."""
        if not isinstance(key, str) or not _HEX_KEY_RE.fullmatch(key):
            return None, 404
        if self.lookup_cached(key) is not None:
            target = self.cache_dir / (key + '.png')
            try:
                return target.read_bytes(), 200
            except OSError:
                pass
        if epoch is not None and epoch < self.current_epoch:
            return None, 409
        with self._lock:
            spec = self._registry.get(key)
        if spec is None:
            return None, 404
        req_epoch = epoch if epoch is not None else spec.get('epoch')
        fut = self._submit(key, spec, req_epoch, abort_on_stale=(epoch is not None))
        try:
            target, _, _, _ = fut.result()
        except _StaleThumbnailError:
            if epoch is None or epoch >= self.current_epoch:
                fut = self._submit(key, spec, epoch, abort_on_stale=(epoch is not None))
                try:
                    target, _, _, _ = fut.result()
                except _StaleThumbnailError:
                    return None, 409
                except Image.DecompressionBombError:
                    return None, 413
                except (OSError, ValueError, SyntaxError, EOFError):
                    return None, 422
            else:
                return None, 409
        except Image.DecompressionBombError:
            return None, 413
        except (OSError, ValueError, SyntaxError, EOFError):
            return None, 422
        try:
            return target.read_bytes(), 200
        except OSError:
            return None, 422

    def generate_sync_batch(self, tasks):
        """Generate multiple uncached thumbnails concurrently (used by sync Python callers)."""
        if not tasks:
            return {}
        results = {}
        if len(tasks) == 1:
            key, path, resolved, sig = tasks[0]
            try:
                results[key] = self._generate_one(
                    key, {'path': path, 'resolved': resolved, 'sig': sig}, None, abort_on_stale=False,
                )
            except (OSError, ValueError, SyntaxError, EOFError, Image.DecompressionBombError) as exc:
                results[key] = exc
            return results
        pool = self._get_pool()
        futures = {}
        for key, path, resolved, sig in tasks:
            spec = {'path': path, 'resolved': resolved, 'sig': sig}
            futures[key] = pool.submit(self._generate_one, key, spec, None, abort_on_stale=False)
        for key, fut in futures.items():
            try:
                results[key] = fut.result()
            except (OSError, ValueError, SyntaxError, EOFError, Image.DecompressionBombError) as exc:
                results[key] = exc
        return results

DEFAULTS = {'input': '', 'output': '', 'remember_output': True, 'settings': {'width': 0, 'height': 0,
            'ppi': 72, 'quality': 100, 'format': 'jpg', 'trim': False, 'fit_policy': 2, 'brightness': 0,
            **DEFAULT_PLACEMENT,
            'input_recursive': True,
            'exclude_junk_dirs': True,
            'junk_dir_keywords': list(DEFAULT_JUNK_DIR_KEYWORDS),
            'prefer_png_over_jpg': True,
            'scale': 100, 'offset_x': 0, 'offset_y': 0,
            'naming': {'folder': '{name}', 'image': '{scene:02}', 'start': 1, 'auto_dedupe': True}},
            'limit': 0, 'preferences_version': PREFERENCES_VERSION}


class Service:
    def __init__(self, data_root, *, nas_root=None):
        self.root = Path(data_root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        for name in ('thumbs', 'previews', 'temp', 'artworks'):
            (self.root / name).mkdir(exist_ok=True)
        self.lock = threading.RLock()
        self.templates = self._read('templates.json', [])
        self.preferences = self._read('preferences.json', copy.deepcopy(DEFAULTS))
        self.preferences.setdefault('remember_output', DEFAULTS['remember_output'])
        preferences_version = self.preferences.get('preferences_version', 0)
        if preferences_version < PREFERENCES_VERSION:
            old = self.preferences.setdefault('settings', {})
            if preferences_version < 2 and (old.get('width'), old.get('height'), old.get('fit')) == (1254, 1254, 'contain'):
                old.update(width=0, height=0)
            if preferences_version < 3:
                old.update(copy.deepcopy(DEFAULT_PLACEMENT))
            if preferences_version < 4:
                old.setdefault('input_recursive', True)
                old.setdefault('exclude_junk_dirs', True)
                old.setdefault('junk_dir_keywords', list(DEFAULT_JUNK_DIR_KEYWORDS))
                old.setdefault('prefer_png_over_jpg', True)
                if isinstance(old.get('naming'), dict):
                    old['naming'].setdefault('auto_dedupe', True)
            self.preferences['preferences_version'] = PREFERENCES_VERSION
            self.save('preferences.json',self.preferences)
        self.history = self._read('history.json', [])
        self.cache = DiskCache(self.root / 'cache', self._read('cache-settings.json', {}).get('limit_bytes', 10 * 1024**3))
        self.scan_cache = DirectoryScanCache()
        self.thumbs = ArtworkThumbnailManager(self.root / 'artworks')
        self.template_probe_ttl = TEMPLATE_PROBE_TTL
        self._template_stale_lock = threading.Lock()
        self._template_stale_cache = {}
        self._template_probe_sem = threading.Semaphore(2)
        self.preview_session = PreviewSession(self.cache)
        self.next_preview_lock = threading.Lock()
        self._quality_lock = threading.Lock()
        self._verified_source = None
        self._snapshot_id = 0
        self.task = {'status': 'idle', 'kind': '', 'message': '选择模板，开始套图。', 'progress': 0,
                     'total': 0, 'results': [], 'preview': [], 'error': ''}
        self.recent_operations = {}
        self.control = None
        self.template_import_active = False
        self.shutting_down = False
        self.batch_cleanup = batch_delete.LocalBatchDeletion(self)
        self.nas = nas_export.NasExports(self, nas_root)
        self.cloud = CloudExports(self)
        self.queue = TaskQueue(self)
        self.batch_cleanup.restore_stops()
        if any(e.get('status') == '运行中' and e.get('kind') != 'nas_batch' for e in self.history):
            self.finish_history()
        self.nas.recover()
        self.adjust_preferences = artwork_adjust_service.load_preferences(self)
        self.cloud.recover()
        rust_engine.is_available()
        for template in self.templates:
            if _is_remote_path(template.get('path', '')):
                self._template_stale(template)

    def _read(self, name, default):
        try:
            return json.loads((self.root / name).read_text(encoding='utf-8'))
        except FileNotFoundError:
            return default

    def save(self, name, value):
        engine.write_json(self.root / name, value)

    def progress_state(self):
        with self.lock:
            self._snapshot_id += 1
            pref_settings = copy.deepcopy(self.preferences.get('settings'))
            result = copy.deepcopy({'nasTransfers': self.nas.uploading,
                                    'nasCleanups': len(self.nas.cleanup_threads), 'cloudJobs': self.cloud.job_snapshots(),
                                    'cloudUploadQueue': self.cloud.upload_queue(),
                                    'cloudTransfers': bool(self.cloud.active or self.cloud.waiting or self.cloud.retry_timers),
                                    'task': self.task, 'queue': self.queue.summary(),
                                    'snapshot_id': self._snapshot_id})
        result['renderEngine'] = rust_engine.engine_info(pref_settings)
        return result

    def _invalidate_template_probe(self, ident=None):
        with self._template_stale_lock:
            if ident is None:
                self._template_stale_cache.clear()
                return
            for key in [k for k in self._template_stale_cache if k[0] == ident]:
                self._template_stale_cache.pop(key, None)

    def _template_stale(self, template):
        path_str = template.get('path', '')
        sig = template.get('signature') or {}
        expected = (sig.get('bytes'), sig.get('mtime'))
        if not path_str:
            return True
        if not _is_remote_path(path_str):
            try:
                stat = Path(path_str).stat()
                return (stat.st_size, stat.st_mtime_ns) != expected
            except OSError:
                return True
        key = (template.get('id', ''), path_str, expected[0], expected[1])
        now = time.monotonic()
        should_probe = False
        with self._template_stale_lock:
            entry = self._template_stale_cache.get(key)
            if entry is not None and entry['checked_at'] > 0 and (now - entry['checked_at']) <= self.template_probe_ttl:
                return entry['stale']
            current_stale = entry['stale'] if entry is not None else False
            if entry is None:
                entry = {'stale': False, 'checked_at': 0.0, 'probing': True}
                self._template_stale_cache[key] = entry
                should_probe = True
            elif not entry['probing']:
                entry['probing'] = True
                should_probe = True
        if should_probe:
            def _probe():
                acquired = self._template_probe_sem.acquire(timeout=1.0)
                if not acquired:
                    with self._template_stale_lock:
                        cur = self._template_stale_cache.get(key)
                        if cur is not None:
                            cur['probing'] = False
                    return
                try:
                    try:
                        stat = Path(path_str).stat()
                        stale = (stat.st_size, stat.st_mtime_ns) != expected
                    except OSError:
                        stale = True
                    with self._template_stale_lock:
                        cur = self._template_stale_cache.get(key)
                        if cur is not None:
                            cur['stale'] = stale
                            cur['checked_at'] = time.monotonic()
                            cur['probing'] = False
                finally:
                    self._template_probe_sem.release()
            threading.Thread(target=_probe, daemon=True, name='template-remote-probe').start()
        return current_stale

    def state(self):
        with self.lock:
            self._snapshot_id += 1
            pref_settings = copy.deepcopy(self.preferences.get('settings'))
            result = copy.deepcopy({'nasTransfers': self.nas.uploading,
                                    'nasCleanups': len(self.nas.cleanup_threads), 'cloudJobs': self.cloud.job_snapshots(),
                                    'cloudUploadQueue': self.cloud.upload_queue(),
                                    'cloudTransfers': bool(self.cloud.active or self.cloud.waiting or self.cloud.retry_timers),
                                    'task': self.task, 'queue': self.queue.summary(),
                                    'snapshot_id': self._snapshot_id,
                                    'templates': self.templates, 'preferences': self.preferences,
                                    'adjust_preferences': self.adjust_preferences, 'nasPreferences': self.nas.preferences,
                                    'history': self.history})
        result['renderEngine'] = rust_engine.engine_info(pref_settings)
        for template in result['templates']:
            template['compatibility'] = compatibility.current(template) or {'status':'pending','issues':[],'warnings':[]}
            template['stale'] = self._template_stale(template)
        result['cache'] = self.cache.summary()
        return result

    def task_state(self):
        with self.lock:
            self._snapshot_id += 1
            return {'task': copy.deepcopy(self.task), 'snapshot_id': self._snapshot_id}

    def close(self):
        self.preview_session.close()
        self._verified_source = None

    def shutdown_pools(self, wait=False):
        self.thumbs.shutdown(wait=wait)

    def update(self, **values):
        with self.lock:
            self.task.update(values)

    def idle_required(self):
        if self.shutting_down:
            raise ValueError('工作台正在关闭，队列已保存')
        if self.task['status'] in ('running', 'paused', 'stopping'):
            raise ValueError('请先等待当前任务完成，或停止并保存进度')

    def start(self, kind, fn, *, queue_id=None, nas_id=None, cloud_id=None, output_directory=None, resume_path=None, failed_only=False):
        with self.lock:
            self.idle_required()
            if resume_path:
                self.batch_cleanup.require_live(str(resume_path))
            self.control = engine.Control()
            task_id=uuid.uuid4().hex
            self.task.update(task_id=task_id,queue_id=queue_id,status='running', kind=kind, message='正在准备…', progress=0, total=0,
                             error='', results=[])
            self.task.pop('nasExportId', None)
            self.task.pop('outputDirectory', None)
            self.task.pop('resumePath', None)
            self.task.pop('failed_only', None)
            if failed_only:
                self.task['failed_only'] = True
            if resume_path:
                self.task['resumePath'] = str(resume_path)
            self.task.pop('cloudExportId', None)
            if cloud_id:
                self.task['cloudExportId'] = cloud_id
            if nas_id:
                self.task['nasExportId'] = nas_id
            if output_directory:
                self.task['outputDirectory'] = str(output_directory)
            if kind == 'adjust_preview':
                self.task.pop('adjust_preview', None)
            if kind == 'adjust_export':
                self.task.pop('adjust_export', None)
        def work():
            final_status = 'done'
            message = '处理完成。'
            error = ''
            try:
                fn()
                stopped = self.control and self.control.stop.is_set()
                message = '已停止并保存进度。' if stopped else '处理完成。'
                if nas_id and not stopped:
                    message = ('本批成品已在本机生成，可在任务队列查看上传进度。' if queue_id
                               else '本批成品和清单已提交，可在批次记录中查看 NAS Excel。')
            except Exception as exc:
                final_status = 'failed'
                error = message = str(exc)
            finally:
                if kind not in ('editor', 'preview', 'adjust_preview', 'adjust_export'):
                    gc.collect()
                with self.lock:
                    stopped = self.control.stop.is_set()
                    try:
                        if kind not in ('editor', 'preview', 'adjust_preview', 'adjust_export'):
                            self.finish_history()
                    except Exception as exc:
                        final_status = 'failed'
                        error = (error + '\n' if error else '') + '批次记录保存失败：' + str(exc)
                        message = error
                    finally:
                        self.control = None
                        self.task.update(status=final_status, error=error, message=message)
                        if kind != 'batch':
                            snapshot = copy.deepcopy(self.task)
                            if stopped and final_status == 'done':
                                snapshot['status'] = 'stopped'
                            self.recent_operations[task_id] = snapshot
                            while len(self.recent_operations) > 24:
                                del self.recent_operations[next(iter(self.recent_operations))]
                        try:
                            self.queue.finished(queue_id, stopped)
                        except Exception as exc:
                            # Keep the on-disk reservation if completion could not be saved.
                            self.queue.running = False
                            self.update(status='failed', error='队列进度保存失败：' + str(exc))
        try:
            threading.Thread(target=work, daemon=True, name='workbench-task').start()
        except RuntimeError as exc:
            with self.lock:
                self.control = None
                self.update(status='failed', error=str(exc), message='任务未能启动')
            raise ValueError('任务未能启动：' + str(exc)) from exc
        return {'ok': True, 'task_id': task_id}

    def finish_history(self):
        for entry in self.history:
            if entry.get('status') != '运行中' or entry.get('kind') == 'nas_batch':
                continue
            try:
                directory = Path(entry['path'])
                if entry.get('kind') == 'flat_batch':
                    counts, samples = batch_recovery.flat_summary(directory / FLAT_BATCH_METADATA, entry['template_names'], {})
                    status = '处理中断'
                else:
                    saved = batch_recovery.stored_state(directory)
                    counts, samples = batch_recovery.record_summary(saved.get('records', {}))
                    status = saved.get('status', '处理中断')
                entry.update(counts=counts, failure_samples=samples,
                             status=batch_recovery.result_status('处理中断' if status == '运行中' else status, counts))
            except (OSError, ValueError, KeyError, TypeError):
                entry['status'] = '处理中断'
        if self.history:
            self.save('history.json', self.history)

    def find(self, ident):
        return next((t for t in self.templates if t['id'] == ident), None) or self._missing()

    @staticmethod
    def _missing():
        raise ValueError('模板不存在，请重新选择')

    def scan(self, paths):
        if not paths:
            raise ValueError('没有选择 PSD')
        if not isinstance(paths, (list, tuple)) or any(
                not isinstance(path, (str, os.PathLike)) or not str(path) for path in paths):
            raise ValueError('PSD 路径无效')
        with self.lock:
            if self.template_import_active:
                raise ValueError('正在导入 PSD，请稍候')
            if self.task['kind'] != 'batch' or self.task['status'] != 'paused':
                return self.start('scan', lambda: self._scan_templates(paths, self.control))
            if self.shutting_down:
                raise ValueError('工作台正在关闭')
            self.template_import_active = True
        try:
            return {'ok': True, 'imported': self._scan_templates(paths)}
        finally:
            with self.lock:
                self.template_import_active = False

    def _scan_templates(self, paths, control=None):
        paths = list(dict.fromkeys(paths))
        failures = []
        imported = 0
        for index, path in enumerate(paths, 1):
            if control:
                self.update(progress=index-1, total=len(paths), message='正在读取 ' + Path(path).name)
            try:
                target = Path(path).resolve()
                with self.lock:
                    previous = next((copy.deepcopy(t) for t in self.templates
                                     if t.get('path') and Path(t['path']).resolve() == target), None)
                if previous and control is None:
                    raise ValueError('暂停期间可导入新 PSD，已有模板请在批次结束后重新导入')
                def report(message):
                    if control:
                        self.update(message=message)
                item = catalog.inspect(path, self.root / 'thumbs', report, previous=previous)
                with self.lock:
                    templates = [t for t in self.templates if t['id'] != item['id']] + [item]
                    self.save('templates.json', templates)
                    self.templates = templates
                self._invalidate_template_probe(item['id'])
                imported += 1
            except Exception as exc:
                failures.append(Path(path).name + '：' + str(exc))
            if control and control.stop.is_set():
                break
        if control:
            self.update(progress=index, total=len(paths))
        if failures:
            raise ValueError('部分模板未导入：\n' + '\n'.join(failures))
        return imported

    def configure(self, ident, scenes):
        with self.lock:
            self.idle_required()
            template = self.find(ident)
            template['scenes'] = catalog.updated_scenes(template, scenes)
            self.close()
            self.save('templates.json', self.templates)
        return {'ok': True}

    @staticmethod
    def _fallback_scene_quality(template):
        return {
            scene['id']: {'acrylic': scene.get('mode') != 'fixed', 'chain': False, 'stake': False}
            for scene in template.get('scenes', ())
            if scene.get('mode') != 'skip'
        }

    def _quality_from_cache(self, template):
        from cache import cache_key
        manifest = self.cache.root / cache_key(template) / 'template.json'
        active = [s for s in template.get('scenes', ()) if s.get('mode') != 'skip']
        try:
            cached = json.loads(manifest.read_bytes())
            scenes = cached['scenes']
            if (cached.get('version', 0) >= engine.VERSION
                    and cached.get('source_digest') == template['digest']
                    and len(scenes) == len(active)):
                from accessory import scene_capabilities
                result = compatibility.report(template, [], cached.get('warnings', ()))
                result['scene_quality'] = {s['id']: scene_capabilities(compiled) for s, compiled in zip(active, scenes)}
                return result
        except (FileNotFoundError, OSError, ValueError, KeyError, TypeError):
            pass
        return None

    def _persist_compatibility(self, ident, value):
        with self.lock:
            current = next((t for t in self.templates if t['id'] == ident), None)
            if current and compatibility.key(current) == value['key']:
                current['compatibility'] = value
                self.save('templates.json', self.templates)

    def ensure_template_quality(self, ident):
        """Lazily backfill scene_quality for a single selected template without scanning others."""
        with self.lock:
            template = copy.deepcopy(self.find(ident))
        current = compatibility.current(template)
        if current and isinstance(current.get('scene_quality'), dict):
            return {'ok': True, 'id': ident, 'compatibility': current,
                    'scene_quality': current['scene_quality'], 'refreshed': False, 'fallback': False}
        with self._quality_lock:
            with self.lock:
                template = copy.deepcopy(self.find(ident))
            current = compatibility.current(template)
            if current and isinstance(current.get('scene_quality'), dict):
                return {'ok': True, 'id': ident, 'compatibility': current,
                        'scene_quality': current['scene_quality'], 'refreshed': False, 'fallback': False}
            report = self._quality_from_cache(template)
            if report is not None:
                self._persist_compatibility(ident, report)
                return {'ok': True, 'id': ident, 'compatibility': report,
                        'scene_quality': report['scene_quality'], 'refreshed': True, 'fallback': False}
            try:
                path = Path(template['path'])
                if not path.is_file():
                    raise FileNotFoundError('原 PSD 文件不存在或已移动')
                if catalog.fingerprint(path)['sha256'] != template['digest']:
                    raise ValueError('原 PSD 文件已修改')
                report = catalog.audit(catalog.PSDImage.open(path), template)
            except Exception as exc:
                fallback = self._fallback_scene_quality(template)
                compat = dict(current or {'status': 'pending', 'issues': [], 'warnings': []}, scene_quality=fallback)
                return {'ok': True, 'id': ident, 'compatibility': compat,
                        'scene_quality': fallback, 'refreshed': False, 'fallback': True, 'reason': str(exc)}
            self._persist_compatibility(ident, report)
            return {'ok': True, 'id': ident, 'compatibility': report,
                    'scene_quality': report['scene_quality'], 'refreshed': True, 'fallback': False}

    def manifest(self, template):
        compatibility.require(template)
        identity = (file_identity(template['path']), template['digest'])
        if self._verified_source != identity:
            self.preview_session.close()
            self._verified_source = None
            if catalog.fingerprint(template['path'])['sha256'] != template['digest']:
                raise ValueError('PSD 已修改，请重新导入并核对场景设置')
            # Do not remember a hash if the file changed after hashing.
            if file_identity(template['path']) != identity[0]:
                raise ValueError('PSD 正在修改，请保存完成后重新导入')
            self._verified_source = identity
        def save_report(value):
            template['compatibility'] = value
            self._persist_compatibility(template['id'], value)
        manifest = self.cache.ensure(template, lambda folder: catalog.compile_template(
            template, folder, lambda message: self.update(message=message),
            report=None if template.get('_legacy_compiler') else save_report))
        if not template.get('_legacy_compiler'):
            current = compatibility.current(template)
            if not (current and isinstance(current.get('scene_quality'), dict)):
                cached_report = self._quality_from_cache(template)
                if cached_report is not None:
                    save_report(cached_report)
        return manifest

    def batch_manifest(self, template, expected_hash):
        """Continue previously started output using exactly its pinned compositor manifest."""
        if not expected_hash:
            return self.manifest(template)
        from cache import cache_key
        legacy = dict(template, _legacy_compiler=True, compatibility=None)
        # Prefer the existing pinned cache before building a newer one that could evict it.
        candidates = [template, legacy]
        for candidate in candidates:
            cached = self.cache.root / cache_key(candidate) / 'template.json'
            if cached.is_file() and hashlib.sha256(cached.read_bytes()).hexdigest() == expected_hash:
                candidates = [candidate]
                break
        reasons = []
        for candidate in candidates:
            try:
                manifest = self.manifest(candidate)
            except ValueError as exc:
                reasons.append(str(exc))
                continue
            if hashlib.sha256(manifest.read_bytes()).hexdigest() == expected_hash:
                return manifest
        detail = '\n' + '\n'.join(dict.fromkeys(reasons)) if reasons else ''
        raise ValueError('模板或场景与原批次不一致，无法沿用原来的出图设置' + detail)

    @staticmethod
    def saved_manifest_hash(directory):
        if not directory:
            return None
        state = Path(directory) / '运行状态.json'
        if state.is_file():
            return json.loads(state.read_text(encoding='utf-8'))['identity']['template_hash']
        return None

    @staticmethod
    def input_images(folder, exclude=None, *, excluded_paths=None, recursive=True,
                     exclude_junk_dirs=False, junk_dir_keywords=None, excluded_dirs=None,
                     prefer_png_over_jpg=False, restored_duplicates=None, filtered_duplicates=None,
                     scan_cache=None, refresh=False, return_hit=False):
        return discover_cached(
            scan_cache,
            folder, engine.EXTENSIONS, exclude=exclude, recursive=recursive,
            excluded_paths=excluded_paths, exclude_junk_dirs=exclude_junk_dirs,
            junk_dir_keywords=junk_dir_keywords, excluded_dirs=excluded_dirs,
            prefer_png_over_jpg=prefer_png_over_jpg, restored_duplicates=restored_duplicates,
            filtered_duplicates=filtered_duplicates, refresh=refresh, return_hit=return_hit,
        )

    def get_artwork_thumbnail(self, key, *, epoch=None):
        return self.thumbs.get_thumbnail_bytes(key, epoch=epoch)

    def artworks(self, folder, offset=0, limit=40, exclude=None, *, query='', skipped=None,
                 recursive=True, exclude_junk_dirs=False, junk_dir_keywords=None,
                 prefer_png_over_jpg=False, restored_duplicates=None,
                 defer_thumbs=False, refresh=False):
        offset=int(offset);limit=min(100,max(1,int(limit)))
        if offset<0:raise ValueError('图片分页位置不能为负数')
        if not str(folder).strip():
            raise ValueError('请选择存在的印花文件夹')
        if not isinstance(query, str) or len(query) > 500:
            raise ValueError('印花搜索词无效')
        if (type(recursive) is not bool or type(exclude_junk_dirs) is not bool
                or type(prefer_png_over_jpg) is not bool or type(defer_thumbs) is not bool
                or type(refresh) is not bool):
            raise ValueError('印花读取规则参数无效')
        from artwork_selection import checked_paths, path_key
        skipped_keys = {path_key(path) for path in checked_paths([] if skipped is None else skipped, '跳过印花')}
        if restored_duplicates is not None:
            checked_paths(restored_duplicates, '恢复副本印花')
        source = Path(fast_resolved_str(folder))
        # Allocate thumb epoch BEFORE scanning so a slow older directory finishing late
        # never supersedes a newer view's active epoch and cancels its thumbnails with 409.
        thumb_epoch = self.thumbs.next_epoch() if defer_thumbs else None
        excluded_paths=[]
        excluded_dirs=[]
        filtered_duplicates=[]
        images, from_cache = self.input_images(
            source, exclude, excluded_paths=excluded_paths, recursive=recursive,
            exclude_junk_dirs=exclude_junk_dirs, junk_dir_keywords=junk_dir_keywords,
            excluded_dirs=excluded_dirs, prefer_png_over_jpg=prefer_png_over_jpg,
            restored_duplicates=restored_duplicates, filtered_duplicates=filtered_duplicates,
            scan_cache=self.scan_cache, refresh=refresh, return_hit=True,
        )
        needle = query.strip().replace('\\', '/').casefold()
        filtered = [path for path in images if needle in source_key(path, source).casefold()] if needle else images
        offset = min(offset, (max(0, len(filtered)-1) // limit) * limit)
        skipped_count = sum(path_key(path) in skipped_keys for path in images) if skipped_keys else 0
        page_paths = filtered[offset:offset+limit]
        is_remote_source = _is_remote_path(source)
        files = []

        if defer_thumbs:
            prefetch_keys = []
            for path in page_paths:
                resolved = fast_resolved_str(path)
                label = source_key(path, source)
                is_dir = fast_is_dir(path, extensions=engine.EXTENSIONS)
                kind = 'triptych' if is_dir else 'image'
                try:
                    sig = fast_signature(path)
                    key = thumbnail_cache_key(resolved, sig)
                    hit = self.thumbs.lookup_cached(key)
                    if hit is not None:
                        width, height, has_alpha = hit
                        files.append(dict(
                            path=resolved, name=label, kind=kind,
                            url='/media/artworks/' + key + '.png',
                            thumb_key=key, thumb_ready=True,
                            width=width, height=height, has_alpha=has_alpha,
                        ))
                    else:
                        self.thumbs.register_pending(key, path, resolved, sig, thumb_epoch)
                        prefetch_keys.append(key)
                        files.append(dict(
                            path=resolved, name=label, kind=kind,
                            url=f'/api/artwork-thumb?key={key}&epoch={thumb_epoch}',
                            thumb_key=key, thumb_ready=False,
                            width=0, height=0, has_alpha=False,
                        ))
                except (OSError, ValueError, Image.DecompressionBombError) as exc:
                    files.append(dict(
                        path=resolved, name=label, kind=kind, url='',
                        thumb_key='', thumb_ready=False, width=0, height=0,
                        has_alpha=False, error='图片无法读取：' + str(exc),
                    ))
            if prefetch_keys and thumb_epoch >= self.thumbs.current_epoch:
                self.thumbs.schedule_prefetch(prefetch_keys, thumb_epoch)
        else:
            pending_tasks = []
            slots = []
            for path in page_paths:
                resolved = fast_resolved_str(path)
                label = source_key(path, source)
                is_dir = fast_is_dir(path, extensions=engine.EXTENSIONS)
                kind = 'triptych' if is_dir else 'image'
                try:
                    sig = artwork_signature(path) if (from_cache and not is_remote_source) else fast_signature(path)
                    key = thumbnail_cache_key(resolved, sig)
                    hit = self.thumbs.lookup_cached(key)
                    if hit is not None:
                        width, height, has_alpha = hit
                        slots.append(('ok', dict(
                            path=resolved, name=label, kind=kind,
                            url='/media/artworks/' + key + '.png',
                            thumb_key=key, thumb_ready=True,
                            width=width, height=height, has_alpha=has_alpha,
                        )))
                    else:
                        pending_tasks.append((key, path, resolved, sig))
                        slots.append(('pending', (key, resolved, label, kind)))
                except (OSError, ValueError) as exc:
                    slots.append(('ok', dict(
                        path=resolved, name=label, kind=kind, url='',
                        thumb_key='', thumb_ready=False, width=0, height=0,
                        has_alpha=False, error='图片无法读取：' + str(exc),
                    )))
            generated = self.thumbs.generate_sync_batch(pending_tasks) if pending_tasks else {}
            for tag, payload in slots:
                if tag == 'ok':
                    files.append(payload)
                    continue
                key, resolved, label, kind = payload
                outcome = generated.get(key)
                if isinstance(outcome, Exception) or outcome is None:
                    files.append(dict(
                        path=resolved, name=label, kind=kind, url='',
                        thumb_key=key, thumb_ready=False, width=0, height=0,
                        has_alpha=False, error='图片无法读取：' + str(outcome or '生成缩略图失败'),
                    ))
                else:
                    thumb_path, width, height, has_alpha = outcome
                    files.append(dict(
                        path=resolved, name=label, kind=kind,
                        url='/media/artworks/' + thumb_path.name,
                        thumb_key=key, thumb_ready=True,
                        width=width, height=height, has_alpha=has_alpha,
                    ))

        excluded_dirs_summary = dict(
            dir_count=len(excluded_dirs),
            image_count=sum(item['image_count'] for item in excluded_dirs),
            dirs=excluded_dirs[:100],
        )
        result = dict(folder=str(source),total=len(filtered),total_all=len(images),skipped_count=skipped_count,
                      offset=offset,files=files,excluded_count=len(excluded_paths),
                      excluded_total=len(excluded_paths),
                      excluded=[source_key(path,source) for path in excluded_paths[:100]],
                      excluded_dirs=excluded_dirs[:100],
                      excluded_dirs_summary=excluded_dirs_summary,
                      auto_filtered_duplicates=filtered_duplicates[:200],
                      auto_filtered_duplicates_count=len(filtered_duplicates),
                      filtered_duplicates_total=len(filtered_duplicates))
        if thumb_epoch is not None:
            result['thumb_epoch'] = thumb_epoch
        return result

    @staticmethod
    def output_directory(value, input_folder=''):
        if not str(value).strip():raise ValueError('请选择输出文件夹')
        output=Path(value).resolve()
        if str(input_folder).strip() and (output==Path(input_folder).resolve() or Path(input_folder).resolve() in output.parents):
            raise ValueError('输出文件夹必须与印花文件夹分开，不能放在印花文件夹内部')
        # Windows reserved names and invalid components must fail before mkdir.
        for part in output.parts[1:]:
            if engine.safe_name(part)!=part or part.endswith((' ','.')):
                raise ValueError('输出文件夹名称无效：'+part)
        return output

    def save_preferences(self, payload):
        with self.lock:
            if self.task.get('kind') not in ('editor', 'preview'):
                self.idle_required()
            settings=engine.settings_checked(payload.get('settings',self.preferences['settings']))
            settings.pop('name_overrides', None)
            input_folder=str(payload.get('input',self.preferences.get('input',''))).strip()
            output_folder=str(payload.get('output',self.preferences.get('output',''))).strip()
            scope = payload.get('placement_scope', self.preferences.get('placement_scope', 'all'))
            if scope not in ('all', 'selected', 'scene'):
                raise ValueError('请选择有效的构图调整范围')
            remember_output=payload.get('remember_output',self.preferences['remember_output'])
            if not isinstance(remember_output,bool):raise ValueError('沿用输出文件夹设置无效')
            destination = payload.get('export_destination', self.preferences.get('export_destination', 'nas'))
            operator = payload.get('export_operator', self.preferences.get('export_operator', ''))
            if destination not in ('cloud', 'nas', 'local') or not isinstance(operator, str) or len(operator) > 64:
                raise ValueError('导出方式或运营无效')
            if input_folder and not Path(input_folder).is_dir():raise ValueError('请选择存在的印花文件夹')
            limit=int(payload.get('limit',self.preferences.get('limit',0)))
            if limit<0:raise ValueError('处理数量不能为负数')
            if output_folder and 'output' in payload:
                output_folder=str(self.output_directory(output_folder,input_folder))
            self.preferences=dict(input=input_folder,output=output_folder,remember_output=remember_output,
                                  export_destination=destination,export_operator=operator,placement_scope=scope,
                                  cloud_group=str(payload.get('cloud_group',self.preferences.get('cloud_group','')))[:128],
                                  settings=settings,limit=limit,preferences_version=PREFERENCES_VERSION)
            self.save('preferences.json',self.preferences)
        return {'ok':True,'renderEngine':rust_engine.engine_info(settings)}

    def open_output(self, path):
        if not str(path).strip():raise ValueError('请选择输出文件夹')
        chosen = Path(path)
        with self.lock:
            nas_entry = next((e for e in self.history if e.get('kind') == 'nas_batch'
                              and chosen in (Path(e['path']), Path(e['output']))), None)
            recorded=[self.preferences.get('output',''), self.adjust_preferences.get('output',''),
                      self.task.get('outputDirectory','')]
            if self.task.get('kind') in ('adjust_export', 'adjust_batch'):
                recorded += self.task.get('results', [])
            recorded += [entry.get(key,'') for entry in self.history if entry.get('kind') != 'nas_batch'
                         for key in ('path','output')]
        if nas_entry:
            return self.nas.open_directory(nas_entry['nas']['exportId'])
        target = chosen.resolve()
        allowed={Path(value).resolve() for value in recorded if value}
        if target not in allowed:raise ValueError('只能打开当前输出文件夹或本机批次记录中的文件夹')
        if not target.is_dir():raise ValueError('输出文件夹还不存在')
        os.startfile(str(target))
        return {'ok':True}

    def open_artwork_folder(self, input_folder, file_path):
        if not str(file_path).strip():
            raise ValueError('未指定印花文件路径')
        base = str(input_folder or self.preferences.get('input', '')).strip()
        if not base or not Path(base).is_dir():
            raise ValueError('请先选择有效的印花文件夹')
        root = Path(base).resolve()
        candidate = Path(file_path)
        if candidate.is_symlink() or (hasattr(candidate, 'is_junction') and candidate.is_junction()):
            raise ValueError('不能打开链接文件路径')
        target = candidate.resolve()
        if root not in target.parents or not target.is_file():
            raise ValueError('只能定位当前印花文件夹内的图片')
        if os.name == 'nt':
            import subprocess
            subprocess.Popen(['explorer', '/select,' + str(target)])
        else:
            os.startfile(str(target.parent))
        return {'ok': True}

    @staticmethod
    def checked_scene(template, scene):
        scenes = [s for s in template['scenes'] if s.get('mode') != 'skip']
        if scene is not None and (type(scene) is not int or not 0 <= scene < len(scenes)):
            raise ValueError('请选择有效的轮播场景')
        return scenes

    def editor(self, ident, source, settings, scene=0):
        template = copy.deepcopy(self.find(ident))
        compatibility.require(template)
        settings = engine.settings_checked(settings)
        self.checked_scene(template, scene)
        if scene is None:raise ValueError('请选择需要编辑的场景')
        requested_source = str(source)
        source = Path(source)
        if source.is_dir():
            images = self.input_images(
                source, settings.get('input_exclude'),
                recursive=bool(settings.get('input_recursive', True)),
                exclude_junk_dirs=bool(settings.get('exclude_junk_dirs', False)),
                junk_dir_keywords=settings.get('junk_dir_keywords'),
                prefer_png_over_jpg=bool(settings.get('prefer_png_over_jpg', False)),
                restored_duplicates=settings.get('restored_duplicate_artworks'),
                scan_cache=self.scan_cache,
            )
            if not images:raise ValueError('印花文件夹里没有支持的图片')
            source = images[0]
        if not source.is_file():raise ValueError('请先选择一张印花图片')
        def work():
            from PIL import ImageOps, Image
            manifest = self.manifest(template)
            with self.preview_session.use(manifest) as renderer:
                data = renderer.data
                def slots(ops):
                    for op in ops:
                        if op['kind']=='slot':yield op
                        if op.get('ops'):yield from slots(op['ops'])
                        if op.get('base_op'):yield from slots([op['base_op']])
                slot = next(slots(data['scenes'][scene]['ops']), None)
                if slot is None:raise ValueError('这个场景是固定图，没有可调整的印花层，请选择换图场景')
                stage = tuple(slot['native_size'])
                base_artwork, owns_base = self.preview_session.load_artwork(source)
                borrowed_id = None if owns_base else id(base_artwork)
                artwork = engine.normalize_edge_alpha(
                    base_artwork, preserve_alpha=settings['fit'] in ('auto', 'cover_bleed'),
                )
                try:
                    if settings.get('trim') and settings['fit']!='auto':
                        bounds=artwork.getchannel('A').getbbox()
                        if bounds:
                            cropped=artwork.crop(bounds)
                            if id(artwork) != borrowed_id:
                                artwork.close()
                            artwork=cropped
                    if settings.get('brightness',0):
                        adjusted=engine.adjust_artwork_brightness(artwork,settings['brightness'])
                        if id(artwork) != borrowed_id:
                            artwork.close()
                        artwork=adjusted
                    prepared, layout = engine.prepare_placement_artwork(artwork,stage,settings['fit'],settings.get('fit_policy',1),settings.get('orientation','original'),settings.get('rotation',0))
                    try:
                        thumb=prepared.copy();thumb.thumbnail((1600,1600),Image.Resampling.LANCZOS)
                        affine=list(layout['affine'])
                        for index in (0,1):affine[index]*=prepared.width/thumb.width
                        for index in (2,3):affine[index]*=prepared.height/thumb.height
                        folder=self.root/'artworks'/'editor';folder.mkdir(exist_ok=True)
                        filename=uuid.uuid4().hex+'.png';thumb.save(folder/filename);thumb.close()
                        self.update(editor=dict(layout,affine=affine,url='/media/artworks/editor/'+filename,
                            stage_width=stage[0],stage_height=stage[1],scene=scene,source=requested_source,
                            template_id=ident,settings=settings),progress=1,total=1)
                        for old in sorted(folder.glob('*.png'),key=lambda p:p.stat().st_mtime,reverse=True)[16:]:
                            if not old.is_symlink() and old.resolve().parent==folder.resolve():old.unlink()
                    finally:
                        if prepared is not artwork and id(prepared) != borrowed_id:
                            prepared.close()
                finally:
                    if id(artwork) != borrowed_id:
                        artwork.close()
                    if owns_base and artwork is not base_artwork:
                        base_artwork.close()
        return self.start('editor',work)

    def preview(self, ident, source, settings, scene=None, draft=False):
        template = copy.deepcopy(self.find(ident))
        compatibility.require(template)
        settings = engine.settings_checked(settings)
        self.checked_scene(template,scene)
        if type(draft) is not bool or (draft and scene is None):
            raise ValueError('快速预览需要选择一个场景，并使用有效的预览模式')
        requested_source = str(source)
        source = Path(source)
        if source.is_dir():
            images = self.input_images(
                source, settings.get('input_exclude'),
                recursive=bool(settings.get('input_recursive', True)),
                exclude_junk_dirs=bool(settings.get('exclude_junk_dirs', False)),
                junk_dir_keywords=settings.get('junk_dir_keywords'),
                prefer_png_over_jpg=bool(settings.get('prefer_png_over_jpg', False)),
                restored_duplicates=settings.get('restored_duplicate_artworks'),
                scan_cache=self.scan_cache,
            )
            if not images:
                raise ValueError('印花文件夹里没有支持的图片')
            source = images[0]
        if not source.is_file() and not source.is_dir():
            raise ValueError('请选择一张印花图片或印花文件夹')
        def work():
            manifest = self.manifest(template)
            preview_stamp=list(artwork_signature(source))
            with self.preview_session.use(manifest, draft=draft) as renderer:
                fit_info=[]
                acrylic_inspection=None
                native_sizes=set()
                def collect(ops):
                    for op in ops:
                        if op['kind']=='slot':native_sizes.add(tuple(op['native_size']))
                        if op.get('ops'):collect(op['ops'])
                        if op.get('base_op'):collect([op['base_op']])
                for candidate_scene in self.preview_session.renderer.data['scenes']:
                    if not candidate_scene.get('fixed'):collect(candidate_scene['ops'])
                preloaded = None
                owns_preloaded = False
                is_single_file = not fast_is_dir(source, extensions=engine.EXTENSIONS)
                if is_single_file:
                    preloaded, owns_preloaded = self.preview_session.load_artwork(source, sig=tuple(preview_stamp))
                try:
                    if preloaded is not None and native_sizes:
                        from accessory_outline import inspect_acrylic_artwork
                        acrylic_inspection = inspect_acrylic_artwork(preloaded)
                    if preloaded is not None and native_sizes and (settings['fit']=='auto' or 'orientation' in settings):
                        direction_source=engine.prepare_cover_artwork(preloaded) if settings['fit']=='cover_bleed' else preloaded
                        turned={0:direction_source}
                        try:
                            for size in sorted(native_sizes):
                                direction=engine.orientation_info(direction_source,size,settings.get('orientation','original'),rotation=settings.get('rotation',0))
                                angle=direction['rotation']
                                if angle in (0,90,180,270) and angle not in turned:turned[angle]=engine.rotate_artwork(direction_source,angle)
                                info=engine.auto_fit_info(turned.get(angle,direction_source),size,policy=settings.get('fit_policy',1)) if settings['fit']=='auto' else dict(mode=settings['fit'],reason={'contain':'等比完整放入','cover':'等比铺满、居中裁切','cover_bleed':'去白边后等比铺满','stretch':'拉伸填满'}[settings['fit']])
                                fit_info.append(dict(size=list(size),mode=info['mode'],rotation=angle,reason=direction['reason']+'；'+info['reason']))
                        finally:
                            for angle, rotated in turned.items():
                                if angle != 0 and rotated is not direction_source and rotated is not preloaded:
                                    rotated.close()
                            if direction_source is not preloaded:
                                direction_source.close()
                    destination = self.root / 'previews' / uuid.uuid4().hex
                    destination.mkdir()
                    previews = []
                    indices=list(range(len(renderer.data['scenes']))) if scene is None else [scene]
                    render_settings = dict(settings)
                    if draft and max(settings['width'], settings['height']) > 720:
                        ratio = 720 / max(settings['width'], settings['height'])
                        render_settings.update(width=max(1, round(settings['width'] * ratio)),
                                               height=max(1, round(settings['height'] * ratio)))
                    render_iter = (renderer.render(source, render_settings, scene_indices=indices, preloaded_image=preloaded)
                                   if preloaded is not None
                                   else renderer.render(source, render_settings, scene_indices=indices))
                    for position, (name, image) in enumerate(render_iter):
                        i=indices[position]
                        if self.control.stop.is_set():
                            image.close()
                            break
                        # Preview is rendered with export settings so framing matches final output.
                        image.save(destination / f'{i}.png', compress_level=1 if draft else 6)
                        previews.append({'name': name, 'url': f'/media/previews/{destination.name}/{i}.png','scene_index':i})
                        image.close()
                        self.update(progress=position + 1, total=len(indices), message='生成场景 ' + name)
                    self.update(preview=previews, preview_quality='draft' if draft else 'full', preview_signature=preview_stamp, preview_manifest=hashlib.sha256(manifest.read_bytes()).hexdigest(), preview_fit=fit_info, preview_acrylic_inspection=acrylic_inspection, preview_template_id=template['id'], preview_settings=settings,
                                preview_source=requested_source, preview_scenes=[
                                    {k: s.get(k,{}) for k in ('id', 'mode', 'targets', 'artwork_roles')} for s in template['scenes']])
                finally:
                    if owns_preloaded and preloaded is not None:
                        preloaded.close()
            # Keep recent previews only; paths checked before any recursive removal.
            import shutil
            folders = sorted((p for p in (self.root / 'previews').iterdir() if p.is_dir()), key=lambda p: p.stat().st_mtime, reverse=True)
            for folder in folders[8:]:
                if folder.resolve().parent == (self.root / 'previews').resolve() and len(folder.name) == 32 and not folder.is_symlink():
                    shutil.rmtree(folder)
        return self.start('preview', work)

    def preview_next_batch(self, data):
        """Render one draft sample without borrowing the batch control or its preview session."""
        from contextlib import ExitStack, closing
        from tempfile import TemporaryDirectory
        from overview import compose_sheet
        from parallel_batch import batch_inputs

        settings = engine.settings_checked(data['settings'])
        mode = data['mode']
        with self.lock:
            template = copy.deepcopy(self.find(data['id']))
        scenes = [s for s in template['scenes'] if s['mode'] != 'skip']
        requested = data['scenes']
        if not isinstance(requested, list) or not requested or not set(requested) <= {s['id'] for s in scenes}:
            raise ValueError('请选择本批要预览的导出场景')
        indices = [i for i, scene in enumerate(scenes) if scene['id'] in requested]
        if mode not in ('single', 'overview') or len(indices) > 100 or (mode == 'single' and len(indices) != 1):
            raise ValueError('单张预览请选择一个场景，总览最多支持 100 个场景')
        if not self.next_preview_lock.acquire(blocking=False):
            raise ValueError('正在生成下一批预览，请稍候')
        try:
            if data.get('source'):
                source = Path(data['source']).resolve()
            else:
                if not data.get('input') or not Path(data['input']).is_dir():
                    raise ValueError('请先选择印花文件夹或预览样图')
                source = batch_inputs(engine, Path(data['input']).resolve(), settings, 1, scan_cache=self.scan_cache)[0][0]
            compatibility.require(template)
            identity = file_identity(template['path'])
            if (catalog.fingerprint(template['path'])['sha256'] != template['digest']
                    or file_identity(template['path']) != identity):
                raise ValueError('PSD 已修改，请重新导入并核对场景设置')
            output = self.root / 'previews' / 'next-batch'
            output.mkdir(exist_ok=True)
            name = uuid.uuid4().hex + ('.png' if mode == 'single' else '.jpg')
            with ExitStack() as stack:
                with self.cache.lock:
                    manifest = self.cache.ensure(template, lambda folder: catalog.compile_template(template, folder))
                    stack.enter_context(self.cache.use(manifest))
                session = stack.enter_context(closing(PreviewSession(self.cache)))
                renderer = stack.enter_context(session.use(manifest, draft=True))
                edge = max(settings['width'], settings['height'])
                if edge > 720:
                    for axis in ('width', 'height'):
                        settings[axis] = max(1, round(settings[axis] * 720 / edge))
                folder = Path(stack.enter_context(TemporaryDirectory(dir=self.root / 'temp')))
                rendered = stack.enter_context(closing(renderer.render(source, settings, scene_indices=indices)))
                items = []
                for index, (label, image) in enumerate(rendered):
                    with image:
                        sample = folder / f'{index}.png'
                        image.save(sample)
                    items.append((sample, label))
                if mode == 'overview':
                    compose_sheet(items, output / name, source.name)
                else:
                    items[0][0].replace(output / name)
            for old in sorted(output.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True)[12:]:
                if old.is_file() and old.suffix in ('.jpg', '.png'):
                    old.unlink(missing_ok=True)
            return dict(url='/media/previews/next-batch/' + name, source=source.name, count=len(items))
        finally:
            self.next_preview_lock.release()

    def invert_overview_selection(self, folder, exclude, added, selected, *,
                                  recursive=True, exclude_junk_dirs=False, junk_dir_keywords=None,
                                  prefer_png_over_jpg=False, restored_duplicates=None):
        if not isinstance(folder, str):
            raise ValueError('印花文件夹无效')
        for paths in (added, selected):
            if not isinstance(paths, list) or any(not isinstance(path, str) or not path.strip() for path in paths):
                raise ValueError('总览印花选择无效')
        candidates = (self.input_images(
            folder, exclude, recursive=recursive, exclude_junk_dirs=exclude_junk_dirs,
            junk_dir_keywords=junk_dir_keywords, prefer_png_over_jpg=prefer_png_over_jpg,
            restored_duplicates=restored_duplicates, scan_cache=self.scan_cache,
        ) if folder.strip() else [])
        candidates.extend(Path(path) for path in added
                          if Path(path).is_file() and Path(path).suffix.lower() in engine.EXTENSIONS)
        selected_paths = {Path(path).resolve() for path in selected}
        result = [str(path) for path in dict.fromkeys(path.resolve() for path in candidates)
                  if path not in selected_paths]
        if len(result) > 100:
            raise ValueError('反选后超过总览上限 100 张，请缩小印花范围')
        return {'selected': result}

    def overview(self, ident, sources, settings, scene=None):
        template=copy.deepcopy(self.find(ident))
        compatibility.require(template)
        settings=engine.settings_checked(settings)
        if not isinstance(sources,list) or not 1<=len(sources)<=100:raise ValueError('请选择 1–100 张印花')
        paths=list(dict.fromkeys(str(Path(p).resolve()) for p in sources))
        if any(not Path(p).is_file() or Path(p).suffix.lower() not in engine.EXTENSIONS for p in paths):raise ValueError('所选印花已不存在或格式不支持')
        if scene is None and len(paths)!=1:raise ValueError('整套总览一次选择一张印花')
        scenes=[s for s in template['scenes'] if s.get('mode')!='skip']
        if scene is not None and (isinstance(scene,bool) or not isinstance(scene,int) or scene<0 or scene>=len(scenes)):raise ValueError('请选择有效的轮播场景')
        if scene is None and len(scenes)>100:raise ValueError('整套场景超过 100 张，请减少导出场景')
        def work():
            from overview import compose_sheet
            from artwork_sources import signature
            folder=self.root/'previews'/'overview-cache';folder.mkdir(exist_ok=True)
            manifest=self.manifest(template)
            manifest_digest=hashlib.sha256(manifest.read_bytes()).hexdigest()
            items=[]
            with self.cache.use(manifest):
                renderer=engine.Renderer(manifest, lazy_python_assets=(rust_engine.is_available() and settings.get('engine_mode', 'auto') != 'python'))
                try:
                    indices=list(range(len(renderer.data['scenes']))) if scene is None else [scene]
                    total=len(paths)*len(indices)
                    self.update(total=total,progress=0)
                    non_pixel=('naming','input_layout','input_exclude','input_recursive','exclude_junk_dirs',
                               'junk_dir_keywords','prefer_png_over_jpg','restored_duplicate_artworks',
                               'name_overrides','skipped_artworks','engine_mode','performance_mode')
                    pixel_settings={k:v for k,v in settings.items() if k not in non_pixel}
                    expected_scenes=[{k:s.get(k,{}) for k in ('id','mode','targets','artwork_roles')} for s in template['scenes']]
                    for source in paths:
                        stamp=signature(source);targets={}
                        with self.lock:previous=copy.deepcopy(self.task)
                        reusable=(previous.get('preview_quality', 'full')=='full' and previous.get('preview_signature')==list(stamp) and previous.get('preview_manifest')==manifest_digest and previous.get('preview_template_id')==ident and {k:v for k,v in previous.get('preview_settings',{}).items() if k not in non_pixel}==pixel_settings and previous.get('preview_source')==source and previous.get('preview_scenes')==expected_scenes)
                        for index in indices:
                            if self.control.stop.is_set():return
                            key=hashlib.sha256(json.dumps([engine.PLACEMENT_VERSION,manifest_digest,str(manifest.parent),source,stamp,pixel_settings,index],sort_keys=True).encode()).hexdigest()
                            target=folder/(key+'.png');targets[index]=target
                            previews=previous.get('preview',[])
                            preview=next((p for position,p in enumerate(previews) if p.get('scene_index',position)==index),None)
                            if not target.exists() and reusable and preview:
                                candidate=(self.root/preview['url'].removeprefix('/media/')).resolve()
                                if candidate.is_relative_to((self.root/'previews').resolve()) and candidate.is_file():
                                    from PIL import Image
                                    with Image.open(candidate) as image:image.thumbnail((900,900));image.save(target)
                        missing=[index for index in indices if not targets[index].exists()]
                        if missing:
                            rendered=renderer.render(source,settings,scene_indices=missing)
                            try:
                                for index,(_,image) in zip(missing,rendered):
                                    try:
                                        if self.control.stop.is_set():return
                                        image.thumbnail((900,900));image.save(targets[index])
                                    finally:image.close()
                                    self.update(message='正在生成总览场景 '+renderer.data['scenes'][index]['name'])
                            finally:rendered.close()
                        if signature(source)!=stamp:
                            for target in targets.values():target.unlink(missing_ok=True)
                            raise ValueError('印花在生成过程中发生变化，请重新生成')
                        for index in indices:
                            target=targets[index];target.touch()
                            name=('场景 '+renderer.data['scenes'][index]['name']) if scene is None else Path(source).parent.name+'/'+Path(source).name
                            items.append((target,name));self.update(progress=len(items),message=f'正在生成总览 {len(items)}/{total}')
                    title=template['name']+(' · 整套总览' if scene is None else ' · 场景 '+renderer.data['scenes'][scene]['name']+' · 多印花总览')
                finally:
                    renderer.close()
                result=folder/(uuid.uuid4().hex+'.jpg');size=compose_sheet(items,result,title)
                self.update(overview=dict(url='/media/previews/overview-cache/'+result.name,title=title,count=len(items),width=size[0],height=size[1],template_id=ident))
            keep={p for p,_ in items}|{result}
            for old in sorted(folder.iterdir(),key=lambda p:p.stat().st_mtime,reverse=True)[256:]:
                if old.is_file() and old not in keep and not old.is_symlink():old.unlink()
        return self.start('overview',work)

    def save_overview(self,folder,operation_id=None):
        with self.lock:
            task = self.recent_operations.get(operation_id) if operation_id is not None else self.task
            if task is None:
                task = self.task if self.task.get('task_id') == operation_id else {}
            result = copy.deepcopy(task.get('overview')) if operation_id is None or task.get('kind') == 'overview' and task.get('status') == 'done' else None
        if not result:raise ValueError('请先生成总览图')
        source=(self.root/result['url'].removeprefix('/media/')).resolve()
        if not source.is_relative_to((self.root/'previews').resolve()) or not source.is_file():raise ValueError('总览图已过期，请重新生成')
        destination=Path(folder)
        if not destination.is_dir():raise ValueError('请选择存在的保存文件夹')
        target=destination/('套图总览_'+time.strftime('%Y%m%d_%H%M%S')+'_'+uuid.uuid4().hex[:6]+'.jpg')
        with target.open('xb') as stream:stream.write(source.read_bytes())
        return {'path':str(target)}

    @staticmethod
    def _merge_naming_overrides(settings, excluded_paths=None, name_overrides=None):
        merged = copy.deepcopy(settings) if isinstance(settings, dict) else {}
        if excluded_paths is not None:
            from artwork_selection import checked_paths, path_key
            extra = checked_paths(excluded_paths, '跳过印花')
            existing = list(merged.get('skipped_artworks', []))
            seen = {path_key(p) for p in existing}
            for item in extra:
                if path_key(item) not in seen:
                    existing.append(item)
                    seen.add(path_key(item))
            merged['skipped_artworks'] = existing
        if name_overrides is not None:
            if not isinstance(name_overrides, dict):
                raise ValueError('临时命名覆盖设置无效')
            combined = dict(merged.get('name_overrides') or {})
            combined.update(name_overrides)
            merged['name_overrides'] = combined
        return merged

    def batch(self, ids, input_folder, output_folder, settings, limit=0, resume=None, scene_selection=None, *, nas=None, cloud=None, excluded_paths=None, name_overrides=None):
        with self.lock:
            self.idle_required()
        plan = self.prepare_batch(ids, input_folder, output_folder, settings, limit, scene_selection, resume=resume, nas=nas, cloud=cloud,
                                  excluded_paths=excluded_paths, name_overrides=name_overrides)
        if 'cloud' in plan:
            with self.lock:
                self.idle_required()
                self.cloud.register(plan)
                ident = plan['cloud']['exportId']
                return self.start('batch', lambda: self.run_prepared_batch(plan), cloud_id=ident) | {'cloudId':ident}
        if 'nas' in plan:
            with self.nas.admission_lock:
                with self.nas.reserve_for_admission(plan['nas']), self.lock:
                    self.idle_required()
                    self.nas.register(plan)
                    self.nas.remember(plan['nas'])
                    ident = plan['nas']['exportId']
                    return self.start('batch', lambda: self.run_prepared_batch(plan), nas_id=ident) | {
                        'exportId': ident, 'partCount': plan['nas'].get('partCount', 1)}
        return self.start('batch', lambda: self.run_prepared_batch(plan, resume), output_directory=plan['output'],
                          resume_path=resume)

    def preflight(self, data):
        from batch_preflight import run
        return run(self, data, DEFAULT_PLACEMENT)

    def naming_preflight(self, data):
        from batch_preflight import run_naming
        return run_naming(self, data, DEFAULT_PLACEMENT)

    def prepare_batch(self, ids, input_folder, output_folder, settings, limit=0, scene_selection=None, resume=None, *, nas=None, cloud=None, recorded_files=None, excluded_paths=None, name_overrides=None):
        from batch_preflight import select_scenes
        if nas is not None and cloud is not None:
            raise ValueError('每批只能选择一个导出位置')
        archive_date = nas_export.admission_date() if nas is not None else None
        with self.lock:
            templates = [copy.deepcopy(self.find(i)) for i in dict.fromkeys(ids)]
        if not templates:
            raise ValueError('请选择模板')
        if scene_selection is None:
            scene_selection = {}
        if not isinstance(scene_selection, dict) or set(scene_selection) - {t['id'] for t in templates}:
            raise ValueError('本次套图场景选择无效，请重新选择')
        scene_numbers = []
        for template in templates:
            scene_numbers.append(select_scenes(template, scene_selection))
            if not resume:
                compatibility.require(template)
        has_base_skipped = isinstance(settings, dict) and 'skipped_artworks' in settings
        base_skipped_artworks = None
        if excluded_paths and has_base_skipped:
            from artwork_selection import checked_paths
            base_skipped_artworks = checked_paths(settings.get('skipped_artworks'), '跳过印花')
        settings = engine.settings_checked(self._merge_naming_overrides(settings, excluded_paths, name_overrides))
        if nas is not None or cloud is not None:
            settings['format'] = 'jpg'
        settings.pop('batch_scene_ids', None)
        settings.pop('batch_template_name', None)
        if not resume:
            settings.setdefault('input_layout', DEFAULT_PLACEMENT['input_layout'])
            settings.setdefault('input_exclude', DEFAULT_PLACEMENT['input_exclude'].copy())
        from parallel_batch import batch_inputs
        if not str(input_folder).strip() or not Path(input_folder).is_dir():
            raise ValueError('请选择存在的印花文件夹')
        source = Path(input_folder).resolve()
        persistent = cloud is not None and 'operatorId' not in cloud
        self.batch_cleanup.require_input_available(source)
        output = (self.nas.root if nas is not None else self.cloud.root if cloud is not None and not persistent
                  else self.output_directory(output_folder, source))
        if persistent and (output == self.root or self.root in output.parents):
            raise ValueError('请选择工作台数据目录之外的成品文件夹')
        if (nas is not None or cloud is not None and not persistent) and (source == output or source in output.parents or output in source.parents):
            raise ValueError('印花目录必须与 NAS 本机工作目录分开')
        limit = int(limit)
        if recorded_files is None:
            files = batch_inputs(engine, source, settings, limit, scan_cache=None if resume else self.scan_cache)
        else:
            files = []
            for name, size, stamp in recorded_files:
                relative = Path(name)
                if relative.is_absolute() or relative.drive or '..' in relative.parts:
                    raise ValueError('批次记录中的印花路径无效')
                files.append((source / relative, size, stamp))
        flat_plans = None
        if settings.get('output_layout') == 'flat':
            from export_naming import plan_flat_outputs
            flat_plans = plan_flat_outputs(files, scene_numbers, settings, engine.safe_name, source)
        elif nas is None and cloud is None and not resume and 'naming' in settings:
            from export_naming import plan_outputs
            for template_name, scenes in scene_numbers:
                plan_outputs(files, len(scenes), settings, engine.safe_name, source, template_name)
        plan = dict(templates=templates, input=str(source), output=str(output), settings=settings, limit=limit,
                    files=[[fast_relative_posix(path, source), size, stamp] for path, size, stamp in files],
                    scene_selection=copy.deepcopy(scene_selection), scene_numbers=scene_numbers, flat_plans=flat_plans,
                    has_transient_exclusions=bool(excluded_paths),
                    had_base_skipped_key=has_base_skipped,
                    base_skipped_artworks=base_skipped_artworks)
        if nas is not None:
            if isinstance(nas, dict) and 'groupByProduct' not in nas:
                grouped = self.nas.preferences.get('groupedOperators', [])
                if isinstance(grouped, list) and nas.get('operatorId') in grouped:
                    nas = dict(nas, groupByProduct=True)
            plan['nas'] = nas_export.prepare(nas, self.nas.share, plan, files, archive_date)
        if cloud is not None:
            plan['cloud'] = self.cloud.prepare(cloud, plan, files, persistent=persistent)
        return plan

    def run_prepared_batch(self, plan, resume=None):
        if 'explicit' in plan:
            from batch_contract import failed_retry_targets, verify_inputs
            if plan.get('failed_only') is True:
                failed_templates, failed_artworks = failed_retry_targets(self, plan)
                verify_inputs(plan, only_templates=failed_templates, only_artworks=failed_artworks)
                plan = dict(plan, _failed_artworks=sorted(failed_artworks))
            else:
                verify_inputs(plan)
        if 'cloud' in plan:
            return self.cloud.run(plan)
        if 'nas' in plan:
            return self.nas.run(plan)
        return self.run_local_batch(plan, resume)

    def run_local_batch(self, plan, resume=None, *, on_product=None):
        templates, settings = copy.deepcopy(plan['templates']), plan['settings']
        input_folder = Path(plan['input'])
        failed_only = plan.get('failed_only') is True
        with self.lock:
            self.batch_cleanup.require_input_available(input_folder)
            sources = [str(input_folder)]
            if plan.get('explicit'):
                failed_artworks = plan.get('_failed_artworks') if failed_only else None
                for name, _, _ in plan['files']:
                    if failed_artworks is not None and name not in failed_artworks:
                        continue
                    self.batch_cleanup.require_input_available(Path(name))
                    sources.append(name)
            self.control.batch_sources = tuple(sources)
        output, limit = Path(plan['output']), plan['limit']
        files = [(input_folder / name, size, stamp) for name, size, stamp in plan['files']]
        scene_selection, scene_numbers = plan['scene_selection'], plan['scene_numbers']
        flat_plans = plan['flat_plans']
        flat = flat_plans is not None
        explicit = plan.get('explicit')
        retry_states = None
        if explicit:
            from batch_contract import init_retry_progress, render_options, template_files
        queue_id = self.task.get('queue_id')
        cloud_id = plan.get('cloud', {}).get('exportId')
        if resume:
            self.batch_cleanup.require_live(str(resume))
        prior = next((entry for entry in self.history if (resume and entry['path'] == str(resume))
                      or (cloud_id and entry.get('cloudId') == cloud_id) or (queue_id and entry.get('queue_id') == queue_id)), {})
        run_id = prior.get('batch_run_id') or prior.get('task_id') or cloud_id or queue_id or self.task['task_id']
        self.control.sign_local_product = self.batch_cleanup.signer(run_id)
        previous = {tuple(entry['template_ids']): entry['path'] for entry in self.history
                    if (queue_id and entry.get('queue_id') == queue_id or cloud_id and entry.get('cloudId') == cloud_id)}
        saved_paths = set(previous.values())
        if resume:
            saved_paths.add(str(resume))
        saved_entries = {entry['path']: entry for entry in self.history if entry['path'] in saved_paths}
        retry_count = sum(entry.get('counts', {}).get('failed', 0) for entry in saved_entries.values())
        if failed_only:
            if not retry_count:
                raise ValueError('本批没有可重跑的失败项')
            for entry in saved_entries.values():
                batch_recovery.checked_directory(entry)
        history_id = queue_id or next((e.get('queue_id') for e in self.history if resume and e.get('path') == resume), None)
        # Verify every template before creating any batch output. An invalid
        # second template must not leave the first half of a batch exported.
        self.close()
        hashes = []
        prior_flat = previous.get(tuple(t['id'] for t in templates), resume) if flat else None
        frozen_flat = {}
        flat_summaries = {}
        if prior_flat:
            metadata = Path(prior_flat) / FLAT_BATCH_METADATA
            metadata_path = metadata / '批次设置.json'
            frozen_flat = {ident: digest for ident, _, digest in json.loads(metadata_path.read_text(encoding='utf-8'))['templates']}
            if failed_only:
                for index, template in enumerate(templates, 1):
                    directory = metadata / str(index)
                    records = (batch_recovery.stored_state(directory)['records']
                               if (directory / '运行状态.json').is_file() else {})
                    flat_summaries[index] = batch_recovery.record_summary(records, template['name'])
        for index, template in enumerate(templates, 1):
            if self.control.stop.is_set():return
            if failed_only and flat and not flat_summaries[index][0]['failed']:
                hashes.append(frozen_flat[template['id']])
                continue
            if failed_only and not flat:
                path = previous.get((template['id'],), resume)
                if not saved_entries.get(path, {}).get('counts', {}).get('failed'):
                    hashes.append(None)
                    continue
            self._verified_source = None
            self.update(message='检查模板兼容性：' + template['name'])
            expected = frozen_flat.get(template['id']) if flat else self.saved_manifest_hash(previous.get((template['id'],), resume))
            manifest = self.batch_manifest(template, expected)
            if not flat:
                hashes.append(expected)
            if flat:
                with self.cache.use(manifest):
                    hashes.append(hashlib.sha256(manifest.read_bytes()).hexdigest())
        if self.control.stop.is_set():return
        if not queue_id and not failed_only and not resume and not prior:
            with self.lock:
                persisted_settings = copy.deepcopy(settings)
                persisted_settings.pop('name_overrides', None)
                if plan.get('has_transient_exclusions'):
                    if plan.get('had_base_skipped_key'):
                        persisted_settings['skipped_artworks'] = copy.deepcopy(plan.get('base_skipped_artworks') or [])
                    else:
                        prev_skipped = self.preferences.get('settings', {}).get('skipped_artworks')
                        if prev_skipped is None:
                            persisted_settings.pop('skipped_artworks', None)
                        else:
                            persisted_settings['skipped_artworks'] = copy.deepcopy(prev_skipped)
                self.preferences.update(input=str(input_folder), output=str(output), settings=persisted_settings, limit=limit,
                                        preferences_version=PREFERENCES_VERSION)
                self.save('preferences.json', self.preferences)
        # Export independently verifies sources and does not retain an interactive renderer.
        self.close()
        if flat:
            saved = previous.get(tuple(t['id'] for t in templates), resume)
            return self.run_flat_batch(templates, scene_selection, input_folder, output, settings,
                                       files, flat_plans, hashes, scene_numbers, saved, history_id, cloud_id, on_product,
                                       retry_count=retry_count if failed_only else None, summaries=flat_summaries)
        count = len(files)
        render_total = sum(map(len, explicit['products'])) if explicit else len(templates) * count
        if failed_only:
            render_total = retry_count
            if explicit:
                retry_states = init_retry_progress(self, plan)
        finished = 0
        image_pattern = settings.get('naming', {}).get('image', '')
        uses_template_name = any(field == 'template' for _, field, _, _ in Formatter().parse(image_pattern))
        results = []
        for index, template in enumerate(templates):
            if self.control.stop.is_set():
                break
            saved = previous.get((template['id'],), resume)
            original = saved_entries.get(saved, {})
            if failed_only and not original.get('counts', {}).get('failed'):
                if saved:
                    if explicit and original.get('status') in ('已停止', '处理中断'):
                        expected_files = len(template_files(plan, index))
                        saved_counts, saved_samples = batch_recovery.record_summary(
                            batch_recovery.stored_state(Path(saved)).get('records', {})
                        )
                        if saved_counts['failed'] == 0 and saved_counts['success'] >= expected_files:
                            reconciled = dict(original, status='已完成', counts=saved_counts, failure_samples=saved_samples)
                            with self.lock:
                                self.history = [reconciled if h['path'] == str(saved) else h for h in self.history]
                                self.save('history.json', self.history)
                    results.append(str(saved))
                    self.update(results=list(results))
                continue
            self._verified_source = None
            manifest = self.batch_manifest(template, hashes[index])
            template_output = output / engine.safe_name(template['name'])
            selected_files = template_files(plan, index) if explicit else files
            self.update(message='正在套图：' + template['name'])
            batch_folder = None
            def progress(n, total, name, status, dest):
                nonlocal batch_folder
                if n == 0 and not name:
                    batch_folder = Path(dest)
                    entry = {'path': str(dest), 'task_id': self.task['task_id'], 'name': template['name'], 'template_ids': [template['id']],
                             'batch_run_id': run_id,
                             'template_names': [template['name']], 'status': '运行中',
                             'created_at': original.get('created_at') or time.strftime('%Y-%m-%d %H:%M:%S'), 'settings': settings,
                             'input': str(input_folder), 'output': str(output), 'queue_id': history_id,
                             'counts': original.get('counts', {'success': 0, 'failed': 0})}
                    if cloud_id:
                        entry['cloudId'] = cloud_id
                    if explicit:
                        entry['contract_batch_id'] = explicit['batch_id']
                    with self.lock:
                        self.history = [entry] + [h for h in self.history if h['path'] != str(dest)]
                        self.save('history.json', self.history)
                    self.update(results=results + [str(dest)])
                self.update(progress=finished + n, total=render_total,
                            message=f'{template["name"]} · {name} · {status}')
            with self.cache.use(manifest):
                batch_settings = dict(settings)
                if template['id'] in scene_selection:
                    batch_settings['batch_scene_ids'] = scene_selection[template['id']]
                if uses_template_name:
                    batch_settings['batch_template_name'] = template['name']
                explicit_arguments = ({'explicit_output': render_options(self, plan, index, lambda: batch_folder,
                                                                         retry_states=retry_states)}
                                      if explicit else {})
                sku_mode = 'dash' if (cloud_id and 'localOutput' in plan.get('cloud', {})) else None
                dest, state = engine.batch(manifest, input_folder, template_output, batch_settings,
                    limit=limit, resume=saved, control=self.control,
                    progress=progress, input_files=selected_files, sku_mode=sku_mode, **explicit_arguments,
                    **({'failed_only': True} if failed_only else {}),
                    **({'on_product': lambda key, record, **flags:
                        on_product(index, batch_folder, key, record, **flags)} if on_product else {}))
            finished += original['counts']['failed'] if failed_only else len(selected_files)
            records = state['records']
            counts, samples = batch_recovery.record_summary(records)
            entry = {'path': str(dest), 'name': template['name'], 'template_ids': [template['id']],
                     'template_names': [template['name']], 'status': batch_recovery.result_status(state['status'], counts),
                     'created_at': original.get('created_at') or time.strftime('%Y-%m-%d %H:%M:%S'), 'settings': settings,
                     'input': str(input_folder), 'output': str(output), 'queue_id': history_id,
                     'counts': counts, 'failure_samples': samples}
            entry['task_id'] = self.task['task_id']
            entry['batch_run_id'] = run_id
            if cloud_id:
                entry['cloudId'] = cloud_id
            if explicit:
                entry['contract_batch_id'] = explicit['batch_id']
            with self.lock:
                self.history = [entry] + [h for h in self.history if h['path'] != str(dest)]
                self.save('history.json', self.history)
            results.append(str(dest))
            self.update(results=list(results))
            gc.collect()

    def run_flat_batch(self, templates, selection, source, output, settings, files, plans, hashes, scene_numbers, resume,
                       history_id=None, cloud_id=None, on_product=None, *, retry_count=None, summaries=None):
        from artwork_sources import source_key
        from parallel_batch import batch_lock
        if summaries is None:
            summaries = {}

        batch = Path(resume) if resume else engine.unique_dir(output, '高速套图')
        if batch.resolve().parent != output or batch.is_symlink() or batch.is_junction():
            raise ValueError('批次输出目录无效，请检查保存路径')
        metadata = batch / FLAT_BATCH_METADATA
        if metadata.resolve().parent != batch.resolve() or metadata.is_symlink() or metadata.is_junction():
            raise ValueError('批次记录目录无效，请检查保存路径')
        metadata.mkdir(exist_ok=True)
        job_path = metadata / '批次设置.json'
        identity = dict(input=str(source), settings=settings, scene_selection=selection,
                        templates=[[t['id'], t['name'], digest] for t, digest in zip(templates, hashes)],
                        scene_numbers=[numbers for _, numbers in scene_numbers],
                        files=[[source_key(path, source), size, stamp] for path, size, stamp in files])
        original = next((h for h in self.history if h['path'] == str(batch)), {})
        entry = dict(path=str(batch), task_id=self.task['task_id'], output=str(output), input=str(source), kind='flat_batch', queue_id=history_id,
                     batch_run_id=original.get('batch_run_id') or original.get('task_id') or cloud_id or history_id or self.task['task_id'],
                     name='、'.join(t['name'] for t in templates), template_ids=[t['id'] for t in templates],
                     template_names=[t['name'] for t in templates], settings=settings,
                     created_at=original.get('created_at') or time.strftime('%Y-%m-%d %H:%M:%S'), status='运行中',
                     counts=original.get('counts', {'success': 0, 'failed': 0}), failure_samples=original.get('failure_samples', []))

        if cloud_id:
            entry['cloudId'] = cloud_id

        def save_entry():
            with self.lock:
                self.history = [copy.deepcopy(entry)] + [h for h in self.history if h['path'] != entry['path']]
                self.save('history.json', self.history)

        with batch_lock(metadata):
            if resume:
                saved = json.loads(job_path.read_bytes())
                if saved != identity:
                    from parallel_batch import matches_identity
                    repaired = {}
                    for index in range(len(templates)):
                        state_path = metadata / str(index + 1) / '运行状态.json'
                        if state_path.is_file() and state_path.resolve() == state_path:
                            repaired.update({key:row for key, row in json.loads(state_path.read_bytes())['records'].items()
                                             if row.get('input_signature')})
                    if not matches_identity(saved, identity, repaired):
                        raise ValueError('输入文件、模板或输出设置与原批次不同，不能继续该批次')
            else:
                engine.write_json(job_path, identity)
            save_entry()
            self.update(results=[str(batch)])
            completed_attempts = 0
            try:
                for index, template in enumerate(templates):
                    if self.control.stop.is_set():
                        break
                    if retry_count is not None and not summaries[index + 1][0]['failed']:
                        continue
                    summaries.pop(index + 1, None)
                    self._verified_source = None
                    manifest = self.batch_manifest(template, hashes[index])
                    state_dir = metadata / str(index + 1)
                    if state_dir.resolve().parent != metadata.resolve() or state_dir.is_symlink() or state_dir.is_junction():
                        raise ValueError('模板批次记录目录无效')
                    saved_state = (state_dir / '运行状态.json').is_file()
                    if retry_count is not None and not saved_state:
                        continue
                    state_dir.mkdir(exist_ok=True)
                    attempted = 0

                    def progress(n, total, name, status, dest):
                        nonlocal attempted
                        attempted = n
                        self.update(progress=completed_attempts + n, total=retry_count if retry_count is not None else len(templates) * total,
                                    message=f'{template["name"]} · {name} · {status}')

                    with self.cache.use(manifest):
                        if hashlib.sha256(manifest.read_bytes()).hexdigest() != hashes[index]:
                            raise ValueError('模板在批次准备后发生变化，请新建批次')
                        _, state = engine.batch(
                            manifest, source, state_dir, settings,
                            resume=state_dir if saved_state else None,
                            control=self.control, progress=progress,
                            flat_output=dict(root=batch, files=files, plans=plans[index]),
                            **({'failed_only': True} if retry_count is not None else {}),
                            **({'on_product': lambda key, record, **flags:
                                on_product(index, batch, key, record, **flags)} if on_product else {}))
                    completed_attempts += attempted
                    summaries[index + 1] = batch_recovery.record_summary(state['records'], template['name'])
                entry['status'] = '已停止' if self.control.stop.is_set() else '已完成'
            except BaseException:
                entry['status'] = '处理中断'
                raise
            finally:
                # Include untouched templates after a stop as well as this run's attempts.
                entry['counts'], entry['failure_samples'] = batch_recovery.flat_summary(metadata, entry['template_names'], summaries)
                if entry['status'] == '已完成' and sum(entry['counts'].values()) < len(templates) * len(files):
                    entry['status'] = '已停止'
                entry['status'] = batch_recovery.result_status(entry['status'], entry['counts'])
                save_entry()

    def retry_failed(self, path):
        with self.lock:
            self.batch_cleanup.require_live(path)
            return batch_recovery.retry(self, path, FLAT_BATCH_METADATA)

    def resume(self, path):
        with self.lock:
            self.batch_cleanup.require_live(path)
        if any(h.get('path') == path and h.get('kind') == 'adjust_batch' for h in self.history):
            return artwork_adjust_service.resume(self, path)
        entry = next((h for h in self.history if h['path'] == path), None)
        if not entry:
            raise ValueError('这个批次不在本机记录中')
        if entry.get('contract_batch_id'):
            from batch_contract import control_batch
            return control_batch(self, entry['contract_batch_id'], 'retry')
        if entry.get('cloudId'):
            return self.cloud.command(entry['cloudId'], 'retry')
        if entry.get('kind') == 'nas_batch':
            return self.nas.retry(entry['nas']['exportId'])
        def with_current_engine(saved_settings):
            merged = dict(saved_settings)
            with self.lock:
                cur = self.preferences.get('settings', {})
                for key in ('engine_mode', 'performance_mode'):
                    if key in cur:
                        merged[key] = cur[key]
                    else:
                        merged.pop(key, None)
            return merged
        if entry.get('kind') == 'flat_batch':
            job = json.loads((Path(path) / FLAT_BATCH_METADATA / '批次设置.json').read_text(encoding='utf-8'))
            return self.batch(entry['template_ids'], job['input'], entry['output'], with_current_engine(job['settings']),
                              len(job['files']), resume=path, scene_selection=job['scene_selection'])
        state = json.loads((Path(path) / '运行状态.json').read_text(encoding='utf-8'))
        identity = state['identity']
        selection = ({entry['template_ids'][0]: identity['settings']['batch_scene_ids']}
                     if 'batch_scene_ids' in identity['settings'] else None)
        return self.batch(entry['template_ids'], identity['input'], entry['output'],
                          with_current_engine(identity['settings']), len(identity['files']), resume=path, scene_selection=selection)

    def command(self, action, expected_queue_id=None, expected_task_id=None):
        with self.lock:
            if expected_task_id is not None and expected_task_id != self.task.get('task_id'):
                raise ValueError('所选套图任务已结束')
            if expected_queue_id is not None and expected_queue_id != self.task.get('queue_id'):
                raise ValueError('这组任务已结束，请查看当前运行的配对')
            if action == 'shutdown':
                self.shutting_down = True
                action = 'stop-all'
            if action in ('stop-all', 'prepare-update'):
                self.queue.running = False
                self.cloud.stop(closing=self.shutting_down)
                self.nas.stop_uploads(closing=self.shutting_down, preserve=action == 'prepare-update')
                if not self.control:
                    return {'ok': True}
                action = 'stop'
            if not self.control or self.task['status'] not in ('running', 'paused', 'stopping'):
                raise ValueError('当前没有运行中的任务')
            if action == 'stop':
                self.queue.running = False
                self.control.stop.set()
                self.update(status='stopping', message='正在停止，等待当前产品完成后保存进度…')
            elif self.task['kind'] not in ('batch', 'adjust_batch'):
                raise ValueError('只有批量任务可以暂停')
            elif action == 'pause':
                self.control.paused.set()
                self.update(status='paused', message='已请求暂停，正在处理的产品完成后暂停。')
            elif action == 'resume':
                self.control.paused.clear()
                self.update(status='running', message='继续处理…')
            else:
                raise ValueError('任务操作无效')
        return {'ok': True}

    def cache_command(self, action, limit_bytes=None, key=None):
        if action == 'archives':
            return {'archives': self.cache.archived()}
        with self.lock:
            self.idle_required()
            if action in ('archive','restore','purge'):
                return {'ok':True, 'archives': self.cache.change_archive(action,key)}
            if action == 'limit':
                limit_bytes = int(limit_bytes)
                if not 64 * 1024**2 <= limit_bytes <= 1024**4:
                    raise ValueError('缓存容量应在 64 MB 到 1 TB 之间')
                self.close()
                self.cache.limit_bytes = limit_bytes
                self.save('cache-settings.json', {'limit_bytes': limit_bytes})
                self.cache.clean(all_unused=False)
            elif action == 'clean':
                self.close()
                self.cache.clean()
            else:
                raise ValueError('缓存操作无效')
        return {'ok': True}

    def remove(self, ident):
        with self.lock:
            self.idle_required()
            self.close()
            self.templates = [t for t in self.templates if t['id'] != ident]
            self.save('templates.json', self.templates)
        self._invalidate_template_probe(ident)
        return {'ok': True}

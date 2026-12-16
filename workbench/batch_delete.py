"""Remove published local products after a signed, read-only inventory preview."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing, suppress
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import stat
import tempfile
import threading

import batch_recovery
from nas_pinned import Pinned, fingerprint


FLAT = '.套图批次'
STATE = '运行状态.json'
JOURNAL = '批次进度追加.jsonl'
LOCK = '批次运行锁'
HEX = re.compile(r'[0-9a-f]{64}')
BOOKKEEPING = {STATE, JOURNAL, LOCK, '处理记录.csv'}
IMAGE_TYPES = {'.png', '.jpg', '.jpeg'}


def _mac(key, payload):
    data = json.dumps(payload, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode()
    return hmac.new(key, data, hashlib.sha256).hexdigest()


def _valid_dir(path):
    if not path.is_absolute() or path.drive.startswith('\\\\') or '..' in path.parts:
        return False
    if os.name == 'nt':
        import ctypes
        if ctypes.windll.kernel32.GetDriveTypeW(str(path.anchor)) == 4:  # DRIVE_REMOTE
            return False
    try:
        return all(not _link(p) for p in (path, *path.parents)) and path.resolve() == path
    except OSError:
        return False


def _link(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, 'st_file_attributes', 0) & 0x400)


def _relative(name):
    if not isinstance(name, str):
        return None
    part = Path(name)
    if (not part.parts or part.drive or part.root or '..' in part.parts or
            any(':' in component or component.endswith(('.', ' ')) for component in part.parts)
            or part.suffix.lower() not in IMAGE_TYPES):
        return None
    return part


def _under(path, directories):
    return path in directories or any(parent in directories for parent in path.parents)


def _pin_parents(stack, path):
    if not _valid_dir(path):
        raise ValueError('目录包含链接或路径已经改变')
    for parent in reversed((path, *path.parents)):
        if parent != parent.parent:
            pin = Pinned(parent, directory=True)
            stack.callback(pin.close)


def _verified_file(path, identity, digest, *, delete=False):
    with ExitStack() as stack:
        _pin_parents(stack, path.parent)
        file = Pinned(path)
        stack.callback(file.close)
        file.verify(tuple(identity), digest)
        if delete:
            file.dispose()


class LocalBatchDeletion:
    journal = 'batch-deletions.json'
    verify_workers = 8

    def __init__(self, service):
        self.service = service
        self.operations = service._read(self.journal, {})
        self.confirm_locks = {}
        self.deleting = {}
        key_file = service.root / 'batch-file-identity.key'
        if not key_file.exists():
            with tempfile.NamedTemporaryFile(dir=service.root, delete=False) as out:
                out.write(secrets.token_bytes(32))
                out.flush()
                os.fsync(out.fileno())
            temporary = Path(out.name)
            try:
                if os.name == 'nt':
                    os.rename(temporary, key_file)
                else:
                    os.link(temporary, key_file)
            except FileExistsError:
                pass
            finally:
                temporary.unlink(missing_ok=True)
        self.key = key_file.read_bytes()
        if len(self.key) != 32:
            raise ValueError('本机批次文件身份密钥损坏，请恢复工作台数据备份')
        self.preview_key = secrets.token_bytes(32)

    def signer(self, run):
        def sign(root, state_dir, source, record):
            return _mac(self.key, ['product', run, str(root), str(state_dir), source,
                                   record['outputs'], record['local_ids'], record['sha256']])
        return sign

    def owned_ids(self, entry, root, directory, source, record):
        proof = record.get('local_proof')
        run = entry.get('batch_run_id')
        if run and isinstance(proof, str) and HEX.fullmatch(proof):
            try:
                if hmac.compare_digest(proof, self.signer(run)(root, directory, source, record)):
                    return record['local_ids']
            except (KeyError, ValueError, TypeError):
                pass
        return {}

    def cloud_stopped(self, ident):
        return bool(ident and any(ident == op['cloud'] for op in self.operations.values()))

    def queue_stopped(self, ident):
        return bool(ident and any(ident == op['queue'] for op in self.operations.values()))

    def require_live(self, path):
        if any(path in op['paths'] for op in self.operations.values()):
            raise ValueError('这批本地任务已停用，请返回批次记录查看清理进度')

    def require_input_available(self, source):
        with self.service.lock:
            if any(_under(source, roots) or any(source in p.parents for p in roots) for roots in self.deleting.values()):
                raise ValueError('所选印花位于正在清理的批次，请等本地清理完成后再选择')

    def _save_operation(self, scope, operation):
        operations = self.operations | {scope: operation}
        # The stop marker must reach disk before either the queue or any product is changed.
        path = self.service.root / self.journal
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent, delete=False) as out:
            temporary = Path(out.name)
            try:
                json.dump(operations, out, ensure_ascii=False)
                out.flush()
                os.fsync(out.fileno())
            except BaseException:
                out.close()
                temporary.unlink(missing_ok=True)
                raise
        try:
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)
        self.operations = operations

    def _stop(self, op):
        service = self.service
        ident = op['cloud']
        if ident and ident in service.cloud.jobs:
            service.cloud.hold(ident)
            service.cloud.jobs.pop(ident)
        if op['queue']:
            jobs = service.queue.jobs.copy()
            for index, job in enumerate(jobs):
                if job['id'] == op['queue'] and job['status'] != 'removed':
                    jobs[index] = {k:v for k,v in job.items() if k != 'plan'} | {'status':'removed', 'results':[]}
                    service.queue._commit(jobs)
                    if not any(j['status'] in ('running', 'pending') for j in jobs):
                        service.queue.running = False
                    break

    def restore_stops(self):
        for operation in self.operations.values():
            self._stop(operation)
            if 'result' in operation:
                self._forget(operation)

    def _forget(self, op):
        service = self.service
        history = [e for e in service.history if e.get('path') not in op['paths']]
        if len(history) != len(service.history):
            service.save('history.json', history)
            service.history = history
        task = service.task
        if (set(task.get('results', ())) & set(op['paths']) or op['queue'] and task.get('queue_id') == op['queue']
                or op['cloud'] and task.get('cloudExportId') == op['cloud']):
            task.update(status='idle', kind='', message='已清理本批本地记录。', results=[], progress=0, total=0, error='')
            for key in ('task_id', 'queue_id', 'cloudExportId', 'outputDirectory', 'contract_progress'):
                task.pop(key, None)

    def _group(self, path):
        service = self.service
        entries = [e for e in service.history if e.get('kind') in (None, 'flat_batch')]
        primary = next((e for e in entries if e.get('path') == path), None)
        queue = cloud = run = None
        if primary:
            queue, cloud = primary.get('queue_id'), primary.get('cloudId')
            run = primary.get('batch_run_id') or primary.get('task_id')
        elif path.startswith('queue:'):
            queue = path.removeprefix('queue:')
        elif path.startswith('cloud:'):
            cloud = path.removeprefix('cloud:')
        else:
            raise ValueError('请从本机套图批次记录选择要清理的任务')
        job = next((j for j in service.queue.jobs if (queue and j['id'] == queue)
                    or (cloud and j.get('cloudId') == cloud)), None)
        if job:
            if job.get('exportId'):
                raise ValueError('NAS 托管交付请在原任务中管理')
            queue = job['id']
            cloud = cloud or job.get('cloudId')
        cloud_job = service.cloud.jobs.get(cloud) if cloud else None
        if cloud_job:
            queue = queue or cloud_job.get('queueId')
        pending = next((op for op in self.operations.values() if 'result' not in op and (
            path in op['paths'] or queue and op['queue'] == queue or cloud and op['cloud'] == cloud)), None)
        if not primary and not pending and (not job or job['status'] == 'removed') and not cloud_job:
            raise ValueError('这批任务不在本机记录中')
        members = [e for e in entries if e is primary or (cloud and e.get('cloudId') == cloud)
                   or (queue and e.get('queue_id') == queue) or (run and (e.get('batch_run_id') or e.get('task_id')) == run)]
        if cloud and (not re.fullmatch(r'[a-f0-9]{32}', cloud) or
                      (not members and not pending and not (cloud_job or {}).get('output') and
                       not (job or {}).get('plan', {}).get('cloud', {}).get('localOutput'))):
            raise ValueError('这批云图没有登记用户本地成品目录')
        if service.control is not None and (
                (queue and service.task.get('queue_id') == queue) or (cloud and service.task.get('cloudExportId') == cloud)
                or any(e.get('task_id') == service.task.get('task_id') or e['path'] == service.task.get('resumePath')
                       for e in members)):
            raise ValueError('这批任务正在工作，请先停止并保存进度，再清理本批')
        if cloud and service.cloud.active == cloud:
            raise ValueError('本批正在上传，请先暂停上传并等待保存进度，再清理本批')
        paths = sorted({e['path'] for e in members})
        scope = 'cloud:' + cloud if cloud else 'queue:' + queue if queue else 'run:' + (run or path)
        details = dict(paths=paths, queue=queue, cloud=cloud)
        return scope, members, job or {}, details

    def _records(self, entry, root, claims, excluded):
        if entry.get('kind') == 'flat_batch':
            metadata = root / FLAT
            dirs = [metadata / str(i) for i in range(1, len(entry.get('template_ids', ())) + 1)]
            excluded.update((metadata / '批次设置.json', metadata / LOCK))
        else:
            dirs = [root]
        for directory in dirs:
            excluded.update(directory / f for f in BOOKKEEPING)
            if (not _valid_dir(directory) or _link(directory / STATE) or _link(directory / JOURNAL)
                    or not (directory / STATE).is_file()):
                continue
            try:
                records = batch_recovery.stored_state(directory)['records']
                if not isinstance(records, dict):
                    continue
            except (OSError, TypeError, ValueError, KeyError):
                continue
            for source, record in records.items():
                if not isinstance(record, dict) or not isinstance(record.get('outputs'), list):
                    continue
                owned = self.owned_ids(entry, root, directory, source, record)
                for name in record['outputs']:
                    relative = _relative(name)
                    if relative is None:
                        continue
                    target = root / relative
                    claims.setdefault(target, None)
                    if name in owned:
                        claims[target] = (owned[name], record['sha256'][name])

    def _cloud_records(self, ident, entries, claims, job):
        from cloud_export import checkpoint_links
        cloud = self.service.cloud
        folder = cloud.root / ident
        if not _valid_dir(folder):
            return 0, None
        if not job and not _link(folder / 'status.json'):
            with suppress(OSError, ValueError):
                job = json.loads((folder / 'status.json').read_bytes())
        uploaded = max(0, int(job.get('confirmed', 0)))
        workbook = Path(job['workbookPath']) if job.get('workbookPath') else None
        if _link(folder / 'plan.json'):
            return uploaded, workbook
        try:
            plan = json.loads((folder / 'plan.json').read_bytes())
            batch = plan['cloud']
            if batch.get('exportId') != ident or not batch.get('localOutput'):
                return uploaded, workbook
            if not _link(folder / 'cloud.sqlite3'):
                with suppress(sqlite3.Error, ValueError, OSError, KeyError):
                    uploaded = max(uploaded, len(checkpoint_links(
                        folder, batch, cloud.api,
                        image_origins=getattr(cloud, 'image_origins', None),
                    )))
            db_path = folder / 'spool.sqlite3'
            if _link(db_path) or not db_path.is_file():
                return uploaded, workbook
            roots = {Path(e['path']):e for e in entries if e.get('cloudId') == ident and e.get('output') == batch['localOutput']}
            with closing(sqlite3.connect(db_path.as_uri() + '?mode=ro', uri=True)) as db:
                if db.execute('SELECT export,batch FROM identity').fetchall() != [(ident, batch['batchId'])]:
                    return uploaded, workbook
                denied = set()
                if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='cloud_ownership'").fetchone():
                    denied = {n for n, in db.execute('SELECT number FROM cloud_ownership WHERE published=0')}
                sql = ('SELECT f.number,f.file,f.sku,f.slot,f.sha,f.dev,f.ino,f.size,f.modified,s.path '
                       'FROM files f JOIN cloud_sources s ON f.number=s.number')
                for number, name, sku, slot, digest, dev, ino, size, mtime, raw in db.execute(sql):
                    if not 1 <= number <= len(batch['rows']) or number in denied:
                        continue
                    row = batch['rows'][number - 1]
                    if (name, sku, slot) != (row['file'], row['sku'], row['slot']) or not HEX.fullmatch(digest):
                        continue
                    target = Path(raw)
                    directory = next((r for r in target.parents if r in roots), None)
                    if directory is None or _relative(name) is None or target.suffix.lower() != '.jpg':
                        continue
                    relative = target.relative_to(directory).as_posix()
                    expected = name if len(plan['templates']) == 1 or plan.get('flat_plans') is not None else name.partition('/')[2]
                    if relative == expected:
                        # A new publication signature always takes precedence over adoption on a resume.
                        if claims.get(target) is None:
                            claims[target] = ([dev, ino, size, mtime], digest)
        except (KeyError, TypeError, ValueError, OSError, sqlite3.Error):
            pass
        return uploaded, workbook

    def _context(self, path):
        """Capture only in-memory state under the service lock. No output I/O here."""
        scope, members, job, op = self._group(path)
        inputs = {e['input'] for e in self.service.history if e.get('input')}
        inputs.update(t['path'] for t in self.service.templates if t.get('path'))
        inputs.update(j['input'] for j in self.service.queue.jobs if j.get('input') and j.get('status') != 'removed')
        for queued in self.service.queue.jobs:
            if queued.get('plan', {}).get('explicit'):
                inputs.update(row[0] for row in queued['plan']['files'])
        if self.service.preferences.get('input'):
            inputs.add(self.service.preferences['input'])
        inputs.update(getattr(self.service.control, 'batch_sources', ()))
        inputs.add(str(self.service.root))
        others = {e['path'] for e in self.service.history if e.get('path') and e['path'] not in op['paths']}
        fields = ('path','output','name','kind','task_id','batch_run_id','queue_id','cloudId','status','template_ids')
        history = [{k: e[k] for k in fields if k in e} for e in members]
        cloud = self.service.cloud.jobs.get(op['cloud'], {})
        cloud = {k: cloud[k] for k in ('render','upload','confirmed','generated','workbookPath','output') if k in cloud}
        queue = {k: job[k] for k in ('status','output','templates') if k in job}
        return dict(scope=scope, members=history, op=op, queue=queue, cloud=cloud, inputs=inputs, others=others)

    def _inventory(self, path, context):
        result, ready, *_ = self._inventory_details(path, context)
        return result, ready

    def _inventory_details(self, path, context):
        scope, members, op = context['scope'], context['members'], context['op']
        job, cloud_job = context['queue'], context['cloud']
        roots, allowed, excluded, claims, retained, observed = [], [], set(), {}, {}, {}
        inputs, others = set(map(Path, context['inputs'])), set(map(Path, context['others']))
        protected = inputs | others
        warnings = []
        for entry in members:
            root = Path(entry['path'])
            roots.append(root)
            output = Path(entry.get('output') or '')
            if (not root.name.startswith('高速套图_') or not output.is_absolute() or output not in root.parents
                    or not _valid_dir(root) or _under(root, inputs | others)
                    or any(root in other.parents for other in others)):
                retained[root] = '目录位置已改变或与其他任务重叠'
                continue
            allowed.append(root)
            if not root.is_dir():
                warnings.append(f'未找到原成品目录，无法核实其中的文件：{root}')
            self._records(entry, root, claims, excluded)
        uploaded, workbook = self._cloud_records(op['cloud'], members, claims, cloud_job) if op['cloud'] else (0, None)
        blocked = set()
        for root in allowed:
            pending = [root] if root.exists() else []
            while pending:
                folder = pending.pop()
                try:
                    with os.scandir(folder) as listing:
                        children = list(listing)
                except OSError:
                    blocked.add(folder)
                    retained[folder] = '目录无法读取'
                    continue
                for child in children:
                    target = Path(child.path)
                    try:
                        # On Windows a cached DirEntry stat omits file ID and hard-link count.
                        info = target.lstat()
                        stamp = (str(info.st_dev), str(info.st_ino), info.st_size, info.st_mtime_ns, info.st_nlink)
                        if stat.S_ISLNK(info.st_mode) or getattr(info, 'st_file_attributes', 0) & 0x400:
                            retained[target] = '链接或重解析点'
                            blocked.add(target)
                        elif stat.S_ISDIR(info.st_mode):
                            pending.append(target)
                            continue
                        elif target in excluded:
                            continue
                        elif target not in claims:
                            retained[target] = '其他文件'
                        observed[target] = stamp
                    except OSError:
                        retained[target] = '文件暂时无法核实'
                        blocked.add(target)
        if workbook and _valid_dir(workbook.parent) and workbook.is_file():
            retained[workbook] = '本机链接表'
        lock_dirs = {Path(e['path']): Path(e['path']) / FLAT if e.get('kind') == 'flat_batch' else Path(e['path'])
                     for e in members if Path(e['path']) in allowed}
        locked_roots = {root for root, directory in lock_dirs.items() if self._valid_lock(directory)}
        ready, missing, candidates = {}, [], []
        for target, proof in claims.items():
            if target in retained or not _under(target, allowed) or _under(target, blocked):
                continue
            if target not in observed:
                missing.append(str(target))
            elif _under(target, protected):
                retained[target] = '原始输入或其他批次文件'
            elif not proof:
                retained[target] = '旧记录缺少原始文件身份证明'
            elif not _under(target, locked_roots):
                retained[target] = '缺少本批原运行锁，无法排除其他写入'
            else:
                try:
                    identity, digest = proof
                    if list(observed[target][:4]) != list(identity) or observed[target][4] != 1:
                        raise ValueError('成品已修改、替换或增加了硬链接')
                except (OSError, ValueError, TypeError) as exc:
                    retained[target] = str(exc)
                else:
                    candidates.append((target, proof, identity, digest))

        def verify_one(item):
            target, proof, identity, digest = item
            try:
                _verified_file(target, identity, digest)
                return target, proof, None
            except (OSError, ValueError, TypeError) as exc:
                return target, proof, str(exc)

        if len(candidates) <= 1:
            verified = [verify_one(item) for item in candidates]
        else:
            workers = max(1, min(self.verify_workers, len(candidates)))
            with ThreadPoolExecutor(max_workers=workers, thread_name_prefix='batch-verify') as pool:
                verified = list(pool.map(verify_one, candidates))
        for target, proof, error in verified:
            if error is None:
                ready[target] = proof
            else:
                retained[target] = error

        examples = [dict(path=str(p), reason=retained[p]) for p in sorted(retained)]
        name = '、'.join(dict.fromkeys(m.get('name', '') for m in members)) or '、'.join(job.get('templates', [])) or '云图批次'
        destination = members[0]['output'] if members else job.get('output') or cloud_job.get('output') or ''
        result = dict(path=path, name=name, paths=op['paths'], historyCount=len(members), deleteCount=len(ready),
                      keepCount=len(retained), missingCount=len(missing), uploadedCount=uploaded, cloud=bool(op['cloud']),
                      retainedExamples=examples[:8], warnings=warnings, outputDirectory=destination)
        snapshot = [scope, result, members, job, cloud_job, sorted((str(p), list(v)) for p,v in ready.items()), sorted(missing), examples,
                    sorted((str(p), v) for p,v in observed.items())]
        result['token'] = _mac(self.preview_key, snapshot)
        return result, ready, allowed, [Path(item) for item in missing], protected

    @staticmethod
    def _cleanup_empty_dirs(targets, allowed_roots, protected):
        roots = {root for root in allowed_roots if _valid_dir(root)}
        if not roots:
            return
        candidates = set()
        for target in targets:
            owner = next((root for root in roots if root in target.parents), None)
            if owner is None:
                continue
            current = target.parent
            while current != owner and owner in current.parents:
                if FLAT in current.relative_to(owner).parts:
                    break
                candidates.add((len(current.parts), current, owner))
                current = current.parent
        for _, directory, owner in sorted(candidates, key=lambda item: (-item[0], str(item[1]))):
            if _under(directory, protected) or any(directory in item.parents for item in protected):
                continue
            if not directory.exists() or _link(directory):
                continue
            if not _valid_dir(directory) or owner not in directory.parents:
                continue
            try:
                with ExitStack() as stack:
                    _pin_parents(stack, directory.parent)
                    info = directory.lstat()
                    if (not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode)
                            or bool(getattr(info, 'st_file_attributes', 0) & 0x400)):
                        continue
                    with os.scandir(directory) as listing:
                        if next(listing, None) is not None:
                            continue
                    os.rmdir(directory)
            except (OSError, ValueError):
                continue

    def preview(self, path):
        with self.service.lock:
            context = self._context(path)
            if context['scope'] in self.deleting:
                raise ValueError('本批正在清理本机成品，请稍后刷新')
        result, _ = self._inventory(path, context)
        with self.service.lock:
            self._check_context(path, context)
        return result

    def _check_context(self, path, context):
        current = self._context(path)
        if any(current[k] != context[k] for k in ('scope', 'members', 'queue', 'cloud', 'op')):
            raise ValueError('本批状态或印花目录已改变，请重新预览后确认')
        roots = set(map(Path, context['op']['paths']))
        for field in ('inputs', 'others'):
            for changed in current[field] ^ context[field]:
                directory = Path(changed)
                if _under(directory, roots) or any(directory in root.parents for root in roots):
                    raise ValueError('本批目录与新的输入或任务重叠，请重新预览')

    @staticmethod
    def _valid_lock(directory):
        lock = directory / LOCK
        try:
            return _valid_dir(directory) and not _link(lock) and fingerprint(lock.lstat())[2] > 0
        except (OSError, ValueError):
            return False

    def delete(self, path, token):
        if not isinstance(token, str) or not HEX.fullmatch(token):
            raise ValueError('请先预览本批，再确认删除')
        with self.service.lock:
            done = self._completed(path, token)
            if done:
                return done
            scope = self._group(path)[0]
            per_batch = self.confirm_locks.setdefault(scope, threading.Lock())
        with per_batch, ExitStack() as locks:
            with self.service.lock:
                done = self._completed(path, token)
                if done:
                    return done
                context = self._context(path)
            # Lock before rebuilding the preview. Another process might have
            # completed or resumed a render since the original inspection.
            from parallel_batch import batch_lock
            for entry in context['members']:
                root = Path(entry['path'])
                directory = root / FLAT if entry.get('kind') == 'flat_batch' else root
                if (root.name.startswith('高速套图_') and Path(entry.get('output') or '') in root.parents
                        and self._valid_lock(directory)):
                    _pin_parents(locks, directory)
                    locks.enter_context(batch_lock(directory, existing=True))
            result, ready, allowed, missing_paths, protected = self._inventory_details(path, context)
            if not hmac.compare_digest(result['token'], token):
                raise ValueError('本批内容或状态已改变，请重新预览后确认')
            op = context['op'].copy()
            op.update(request=path, token=token)
            with self.service.lock:
                self._check_context(path, context)
                self._save_operation(scope, op)
                self._stop(op)
                self.deleting[scope] = set(map(Path, op['paths']))
            # Re-pin the original file at the moment of deletion, so a replacement
            # after the preview can never be removed by a pathname race.
            try:
                for target, (identity, digest) in ready.items():
                    try:
                        _verified_file(target, identity, digest, delete=True)
                    except (OSError, ValueError) as error:
                        raise ValueError('已停用本批任务。文件发生变化或正在使用，请重新预览剩余成品：' + str(target)) from error
                self._cleanup_empty_dirs([*ready.keys(), *missing_paths], allowed, protected)
                response = dict(ok=True, deletedCount=len(ready), keptCount=result['keepCount'],
                                missingCount=result['missingCount'], uploadedCount=result['uploadedCount'])
                with self.service.lock:
                    self._save_operation(scope, op | {'result': response})
                    self._forget(op)
                return response
            finally:
                with self.service.lock:
                    self.deleting.pop(scope, None)

    def _completed(self, path, token):
        for done in self.operations.values():
            if 'result' in done and done['request'] == path and hmac.compare_digest(done['token'], token):
                self._forget(done)
                return done['result']

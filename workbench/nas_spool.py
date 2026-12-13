"""Durable membership and cleanup journal for one opt-in NAS export."""
import json
import os
import re
import sqlite3
import uuid
from contextlib import ExitStack
from pathlib import Path
from time import monotonic

import nas_protocol as smb
from nas_pinned import Pinned, fingerprint


class Ledger:
    def __init__(self, folder, identity, *, create=False):
        self.folder = folder
        self.images = smb.child(folder, 'images')
        path = smb.child(folder, 'spool.sqlite3')
        if not create and not path.is_file():
            raise ValueError('本批本地成品记录缺失')
        self.db = sqlite3.connect(path)
        try:
            if create:
                self.db.executescript("""
                    CREATE TABLE IF NOT EXISTS identity(export TEXT PRIMARY KEY, batch TEXT NOT NULL, seal TEXT);
                    CREATE TABLE IF NOT EXISTS files(number INTEGER PRIMARY KEY, file TEXT, sku TEXT, slot INTEGER,
                        sha TEXT, dev TEXT, ino TEXT, size INTEGER, modified INTEGER,
                        phase TEXT NOT NULL DEFAULT 'local', tomb TEXT);
                """)
                with self.db:
                    self.db.execute('INSERT OR IGNORE INTO identity(export,batch) VALUES(?,?)',
                                    (identity['exportId'], identity['batchId']))
            ids = self.db.execute('SELECT export,batch FROM identity').fetchall()
            if ids != [(identity['exportId'], identity['batchId'])]:
                raise ValueError('本机成品记录的批次身份不符')
        except BaseException:
            self.db.close()
            raise

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.db.close()

    def product(self, record, names, rows, *, reused=False, local_root=None, numbers=None, published_ids=None, repaired=None):
        if record.get('status') != '成功' or record.get('outputs') != names or record.get('count') != len(names):
            raise ValueError('完整套图记录与计划不符')
        repaired_set = set(repaired) if repaired else set()
        entries = []
        values = []
        sources = []
        ownership = []
        for slot, name in enumerate(names):
            number = numbers[slot] if local_root is not None else int(Path(name).stem)
            if not 1 <= number <= len(rows) or (local_root is None and name != f'{number}.jpg'):
                raise ValueError('私有成品编号无效')
            row = rows[number - 1]
            digest = record['sha256'][name]
            if local_root is not None:
                relative = Path(name)
                if relative.is_absolute() or relative.drive or '..' in relative.parts or relative.suffix.lower() != '.jpg':
                    raise ValueError('本批成品路径无效')
                path = local_root / relative
                if path.resolve() != path:
                    raise ValueError('本批成品路径已改变')
                sources.append((number, str(path)))
            else:
                path = self.images / name
            fp = fingerprint(path.lstat())
            if not smb.HASH.fullmatch(digest) or not 0 < fp[2] == record['sizes'][name] <= smb.MAX_IMAGE:
                raise ValueError('NAS 成品须在 25 MiB 以内，且大小与引擎哈希有效：' + name)
            item = dict(file=row['file'], sku=row['sku'], slot=row['slot'], sha256=digest)
            value = (number, row['file'], row['sku'], row['slot'], digest, *fp)
            if reused or local_root is not None:
                previous = self.db.execute('SELECT number,file,sku,slot,sha,dev,ino,size,modified FROM files WHERE number=?', (number,)).fetchone()
                if previous is not None and previous != value:
                    valid_repair = (
                        not reused
                        and name in repaired_set
                        and previous[:5] == value[:5]
                        and previous[7] == value[7]
                        and published_ids is not None
                        and tuple(published_ids.get(name, ())) == fp
                    )
                    if not valid_repair:
                        raise ValueError('已登记的本机成品被替换：' + name)
                if published_ids is not None and (previous is None or name in published_ids):
                    # A matching pre-existing file can be used for delivery without
                    # granting permission to remove the user's original later.
                    ownership.append((number, int(tuple(published_ids.get(name, ())) == fp)))
            values.append(value)
            entries.append((number-1, item))
        with self.db:
            if self.db.execute('SELECT seal FROM identity').fetchone()[0] is not None:
                raise ValueError('已封存批次不能重新登记出图')
            self.db.executemany('INSERT OR REPLACE INTO files(number,file,sku,slot,sha,dev,ino,size,modified) VALUES(?,?,?,?,?,?,?,?,?)', values)
            if sources:
                self.db.executemany('INSERT OR REPLACE INTO cloud_sources(number,path) VALUES(?,?)', sources)
            if ownership:
                self.db.executemany('INSERT OR REPLACE INTO cloud_ownership(number,published) VALUES(?,?)', ownership)
        return entries

    def bind(self, raw):
        digest = smb.digest(raw)
        with self.db:
            current = self.db.execute('SELECT seal FROM identity').fetchone()[0]
            if current not in (None, digest):
                raise ValueError('成品记录已绑定其他清单')
            self.db.execute('UPDATE identity SET seal=?', (digest,))

    def cleanup(self, root, raw, authorize, checkpoint, progress, disk_lock, *, cloud=False):
        manifest = json.loads(raw)
        ident = manifest['exportId']
        batches = root / ('cloud-exports' if cloud else 'nas-exports')
        if (not re.fullmatch('[0-9a-f]{32}', ident) or self.folder != batches / ident
                or self.db.execute('SELECT seal FROM identity').fetchone() != (smb.digest(raw),)):
            raise ValueError('任务私有目录或封存清单不符')
        saved = self.db.execute('SELECT number,file,sku,slot,sha,dev,ino,size,modified,phase,tomb FROM files ORDER BY number').fetchall()
        items = manifest['items']
        if len(saved) != len(items) or not items:
            raise ValueError('本机成品记录数量与封存清单不符')
        with ExitStack() as stack:
            for directory in (root, batches, self.folder, self.images):
                stack.callback(Pinned(directory, directory=True).close)
            pending = []
            completed = 0
            interrupted = False
            for number, (record, item) in enumerate(zip(saved, items), 1):
                checkpoint()
                n, file, sku, slot, digest, dev, ino, size, modified, phase, tomb = record
                if n != number or item != dict(file=file, sku=sku, slot=slot, sha256=digest):
                    raise ValueError('本机成品位置、SKU、图位或哈希与清单不符')
                if phase not in ('local', 'intent', 'moved', 'done'):
                    raise ValueError('本机清理进度无效')
                if phase != 'local':
                    interrupted = True
                if phase == 'done':
                    completed += 1
                    continue
                original = self.images / f'{number}.jpg'
                if phase == 'local':
                    if tomb is not None:
                        raise ValueError('本机清理记录含意外目标')
                    retired = self.images / f'.cleanup-{uuid.uuid4().hex}-{number}.jpg'
                else:
                    if not isinstance(tomb, str) or not re.fullmatch(r'\.cleanup-[a-f0-9]{32}-'+str(number)+r'\.jpg', tomb):
                        raise ValueError('本地清理临时名称无效')
                    retired = self.images / tomb
                source_exists, retired_exists = os.path.lexists(original), os.path.lexists(retired)
                if source_exists and (phase == 'moved' or retired_exists):
                    raise ValueError('本机成品路径出现额外或替换文件：' + original.name)
                if not source_exists and not retired_exists and phase != 'moved':
                    raise ValueError('本机成品手动缺失，未完成清理：' + original.name)
                if retired_exists and phase == 'local':
                    raise ValueError('本机清理目标已存在')
                handle = None
                if source_exists or retired_exists:
                    handle = Pinned(original if source_exists else retired)
                    stack.callback(handle.close)
                    with disk_lock:
                        handle.verify((dev,ino,size,modified), digest)
                pending.append((number, handle, retired, phase, source_exists))
            if not pending:
                return completed
            fresh_until = authorize(interrupted)
            for number, handle, retired, phase, at_source in pending:
                checkpoint()
                if fresh_until is not None and monotonic() > fresh_until:
                    fresh_until = authorize(True)
                    checkpoint()
                if at_source:
                    if phase == 'local':
                        with self.db:
                            self.db.execute("UPDATE files SET phase='intent',tomb=? WHERE number=?", (retired.name,number))
                    handle.rename(retired)
                # Durable proof that the program took the original name before unlinking.
                if phase != 'moved':
                    with self.db:
                        self.db.execute("UPDATE files SET phase='moved' WHERE number=?", (number,))
                if handle is not None:
                    handle.dispose()
                with self.db:
                    self.db.execute("UPDATE files SET phase='done' WHERE number=?", (number,))
                completed += 1
                progress(completed)
            return completed


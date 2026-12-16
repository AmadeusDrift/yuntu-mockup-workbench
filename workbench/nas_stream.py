"""Send complete product records while the renderer still owns the foreground task."""
import threading
import time
from collections import deque

import nas_protocol as smb


class RenderUploads:
    def __init__(self, manager, identity, folder, control):
        self.manager, self.identity, self.folder, self.control = manager, dict(identity), folder, control
        self.changed = threading.Condition()
        self.target_lock = threading.Lock()
        self.destination = None
        self.queue = deque()
        self.workers = self.inflight = self.generated = 0
        self.confirmed = {}
        self.remaining = {}
        self.first_complete = None
        self.failure = None
        self.sealed = False
        self.first_generated = self.first_written = self.last_written = None
        self.last_report = 0

    def product(self, entries):
        now = time.time()
        with self.changed:
            self.generated += len(entries)
            self.remaining[entries[0][1]['sku']] = len(entries)
            self.first_generated = self.first_generated or now
            if self.failure is None and not self.sealed:
                self.queue.extend(entries)
                limit = getattr(self.manager, 'image_writer_limit', 4)
                while self.workers < limit and self.workers < len(self.queue) + self.inflight:
                    self.workers += 1
                    self.manager.image_workers.submit(self._work)
            report = self.generated == len(entries) or time.monotonic() - self.last_report >= .25
            if report:
                self.last_report = time.monotonic()
            generated = self.generated
        if report or generated == len(self.identity['rows']):
            self.manager._metrics(self.identity['exportId'], localImageCount=generated,
                                  firstSetCompletedAt=self.first_generated, lastSetCompletedAt=now)

    def _target(self):
        with self.target_lock:
            if self.destination is None:
                if not self.identity.get('directoryReserved'):
                    with self.manager.admission_lock:
                        assigned = self.manager.allocate(self.identity, reserve=True, required=True,
                                                         first=self.identity['directoryNumber'])
                    self.identity.update(assigned)
                    self.manager._metrics(self.identity['exportId'], **assigned)
                self.destination = smb.child(self.manager.share, 'incoming/成品/' + self.identity['sourceDirectory'])
                if not self.destination.is_dir():
                    raise ConnectionError('本批预留的 NAS 目录暂不可用')
            return self.destination

    def _work(self):
        while True:
            with self.changed:
                if (self.sealed or self.failure or not self.queue or self.manager.closed.is_set()
                        or self.control.stop.is_set() or self.control.paused.is_set()):
                    self.workers -= 1
                    self.changed.notify_all()
                    return
                index, item = self.queue.popleft()
                self.inflight += 1
            try:
                target = smb.child(self._target(), item['file'])
                smb.publish_jpeg(target, self.folder/'images'/f'{index+1}.jpg', item['sha256'], reserved=True)
                now = time.time()
                with self.changed:
                    self.confirmed[index] = (item['sha256'], now)
                    self.first_written = self.first_written or now
                    self.last_written = max(self.last_written or 0, now)
                    count = len(self.confirmed)
                    self.remaining[item['sku']] -= 1
                    first_set = self.first_complete is None and self.remaining[item['sku']] == 0
                    if first_set:
                        self.first_complete = now
                    report = first_set or count == 1 or time.monotonic()-self.last_report >= .25
                    if report:
                        self.last_report = time.monotonic()
                if report:
                    self.manager._metrics(self.identity['exportId'], writtenImageCount=count,
                                          firstImageWrittenAt=self.first_written, lastImageWrittenAt=self.last_written,
                                          **({'firstSetUploadedAt': now, 'firstUploadedSku': item['sku']} if first_set else {}))
            except Exception as exc:
                with self.changed:
                    if self.failure is None or isinstance(self.failure, smb.DestinationConflict):
                        self.failure = exc
                    self.queue.clear()
            finally:
                with self.changed:
                    self.inflight -= 1
                    self.changed.notify_all()

    def finish(self, *, wait):
        with self.changed:
            self.sealed = True
            self.queue.clear()
            if wait:
                self.changed.wait_for(lambda: self.inflight == 0)
            return self.identity['sourceDirectory'], self.confirmed.copy(), self.failure


"""Authorize cleanup from a recent new submission or a one-use NAS verification reply."""
import json
import re
import time

import engine
import nas_protocol as smb
import nas_group
from nas_spool import Ledger


def perform(manager, ident):
    if not re.fullmatch('[a-f0-9]{32}', ident):
        raise ValueError('本批编号无效')
    folder = smb.child(manager.service.root, 'nas-exports/' + ident)
    with manager.service.lock:
        info = dict(manager._entry(ident)['nas'])
        fresh = manager.fresh_requests.pop(ident, None)
    plan = manager._saved_plan(ident)['nas']
    if (plan.get('spoolVersion') != 2 or info.get('spoolVersion') != 2
            or plan['shareRoot'] != str(manager.share) or info['shareRoot'] != str(manager.share)):
        raise ValueError('本批未启用本地清理或共享位置有变化')
    raw = smb.child(folder, 'manifest.json').read_bytes()
    digest = smb.digest(raw)
    items = json.loads(smb.child(folder, 'items.json').read_bytes())
    if digest != info.get('manifestSha256') or raw != nas_group.seal_bytes(plan | info, items):
        raise ValueError('本机封存清单或批次身份发生变化')
    def checkpoint():
        if manager.closed.is_set():
            raise InterruptedError('工作台关闭，保留清理进度')
    def receipt():
        detail = manager._receipt(info, raw, include_items=True)
        if detail['status'] != 'ready' or detail['workbookSha256'] != info.get('workbookSha256'):
            raise ValueError('本批回执或工作簿未通过核对')
        return detail
    def authorize(partial):
        checkpoint()
        ready = receipt()
        verified = smb.utc_time(ready.get('verifiedAt'))
        recent = (not partial and fresh and fresh[0] == digest and verified
                  and 0 <= time.monotonic() - fresh[1] <= manager.fresh_seconds
                  and abs(time.time() - verified.timestamp()) <= manager.fresh_seconds)
        if recent:
            manager._details(ident, cleanupProof='fresh', cleanupStatus='cleaning')
            return fresh[1] + manager.fresh_seconds
        checks = []
        for part in nas_group.requests(raw):
            detail = smb.inspect_result(manager.share, part) if info.get('partCount', 1) > 1 else ready
            if detail['status'] != 'ready':
                raise ValueError('有分批回执尚未通过校验')
            checks.append((smb.verification_request(part), detail['imageCount'], detail['workbookSha256']))
        manager._details(ident, cleanupProof='nonce', cleanupNonce=checks[0][0]['nonce'],
                         cleanupStatus='waiting_verification')
        for req, _, _ in checks:
            content = smb.encoded(req)
            path = 'incoming/导出请求/{operatorId}/{exportId}.{nonce}.verify.json'.format(**req)
            if not smb.publish(smb.child(manager.share, path), smb.digest(content), lambda f: f.write(content), checkpoint):
                raise ValueError('本次复核编号已存在，请重新复核')
        timeout = manager.verify_timeout
        if len(items) > 10000:
            timeout += 120 * (len(items) // 10000)
        deadline = time.monotonic() + timeout
        replies = []
        for req, count, workbook_hash in checks:
            while True:
                checkpoint()
                try:
                    replies.append(smb.verification_receipt(manager.share, req, count, workbook_hash))
                    break
                except FileNotFoundError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError('等待本次 NAS 复核超时')
                    manager.closed.wait(manager.verify_interval)
        receipt()  # Validate the live workbook and its ready response after waiting for the nonce.
        engine.write_json(smb.child(folder, 'cleanup-verification.json'),
                          replies[0] if len(replies) == 1 else {'parts': replies})
        manager._details(ident, cleanupStatus='cleaning')
    def progress(count):
        if count == 1 or count == len(items) or time.monotonic() - last[0] >= .5:
            manager._details(ident, cleanedCount=count)
            last[0] = time.monotonic()
    checkpoint()
    ready = receipt()
    engine.write_json(smb.child(folder, 'result.json'), dict(exportId=ident, batchId=info['batchId'],
                      operatorId=info['operatorId'], sourceDirectory=info['sourceDirectory'], manifestSha256=digest, **ready))
    manager._details(ident, cleanupStatus='checking', cleanupMessage='')
    last = [0.]
    with Ledger(folder, plan) as ledger:
        count = ledger.cleanup(manager.service.root, raw, authorize, checkpoint, progress, manager.cleanup_disk)
    manager._details(ident, cleanupStatus='cleaned', cleanedCount=count, cleanedAt=time.time(), cleanupMessage='')


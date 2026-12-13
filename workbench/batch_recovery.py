"""Recovery from existing local production records without admitting a new batch."""
import json
from pathlib import Path


def record_summary(records, template=None):
    counts = dict(success=0, failed=0)
    samples = []
    for source, row in records.items():
        if row.get('status') == '成功':
            counts['success'] += 1
        elif row.get('status') == '失败':
            counts['failed'] += 1
            if len(samples) < 5:
                samples.append(dict(source=source, error=row.get('error', ''), **({'template':template} if template else {})))
    return counts, samples


def result_status(status, counts):
    if status == '已完成' and counts['failed']:
        return '部分失败' if counts['success'] else '全部失败'
    return status


def stored_state(directory):
    from parallel_batch import replay_journal
    path = directory / '运行状态.json'
    if path.resolve() != path:
        raise ValueError('批次记录路径已改变')
    state = json.loads(path.read_bytes())
    replay_journal(directory, state, repair=False)
    return state


def flat_summary(metadata, template_names, summaries):
    counts, samples = dict(success=0, failed=0), []
    for index, name in enumerate(template_names, 1):
        if index in summaries:
            current, failed = summaries[index]
        else:
            directory = metadata / str(index)
            if not (directory / '运行状态.json').is_file():
                continue
            current, failed = record_summary(stored_state(directory)['records'], name)
        for key in counts:
            counts[key] += current[key]
        samples.extend(failed[:5 - len(samples)])
    return counts, samples


def production_entry(entry, *, allow_contract=False):
    if entry.get('kind') not in (None, 'flat_batch'):
        return False
    if entry.get('contract_batch_id') and not allow_contract:
        return False
    return bool(entry.get('counts', {}).get('failed'))


def checked_directory(entry):
    path = Path(entry['path'])
    if (not path.is_absolute() or path.resolve() != path or not path.is_dir()
            or Path(entry['output']).resolve() not in path.parents):
        raise ValueError('原批次结果目录已移动或路径已改变，请恢复原位置')
    return path


def check_cloud(service, ident):
    cloud = service.cloud
    job = cloud.jobs.get(ident)
    if not job or job['render'] != 'interrupted' or (cloud.root / ident / 'items.json').exists():
        raise ValueError('这批成品已交付或仍在处理，请查看原批次进度')
    if ident == cloud.active or ident in cloud.waiting or ident in cloud.retry_timers:
        raise ValueError('本批上传正在收尾，请稍后重跑失败项')


def retry(service, path, metadata):
    with service.lock:
        service.idle_required()
        entry = next((h for h in service.history if h.get('path') == path), None)
        if not entry:
            raise ValueError('这个批次不在本机记录中')
        is_contract = bool(entry.get('contract_batch_id'))
        if not production_entry(entry, allow_contract=is_contract):
            raise ValueError('本批没有可单独重跑的失败项')
        directory = checked_directory(entry)
        queue_id = entry.get('queue_id')
        if queue_id and any(j['id'] == queue_id and j['status'] != 'removed' for j in service.queue.jobs):
            return service.queue.command('retry_failed', queue_id)
        if is_contract:
            raise ValueError('本批没有可单独重跑的失败项')
        ident = entry.get('cloudId')
        if ident:
            check_cloud(service, ident)
            plan = json.loads((service.cloud.root / ident / 'plan.json').read_bytes())
            if plan['cloud']['exportId'] != ident or plan['cloud'].get('localOutput') != entry['output']:
                raise ValueError('本机云图计划与本批身份不一致')
            return service.start('batch', lambda: service.run_prepared_batch(dict(plan, failed_only=True)),
                                 cloud_id=ident, output_directory=entry['output']) | {'cloudId':ident}
        if entry.get('kind') == 'flat_batch':
            job_path = directory / metadata / '批次设置.json'
            if job_path.resolve() != job_path:
                raise ValueError('原批次设置文件路径已改变')
            identity = json.loads(job_path.read_bytes())
            selection = identity['scene_selection']
        else:
            job_path = directory / '运行状态.json'
            if job_path.resolve() != job_path:
                raise ValueError('原批次记录路径已改变')
            identity = json.loads(job_path.read_bytes())['identity']
            selected = identity['settings'].get('batch_scene_ids')
            selection = {entry['template_ids'][0]:selected} if selected is not None else {}
        if identity['input'] != entry['input']:
            raise ValueError('印花目录与原批次记录不一致')
        plan = service.prepare_batch(entry['template_ids'], identity['input'], entry['output'], identity['settings'],
                                     len(identity['files']), selection, resume=path, recorded_files=identity['files'])
        return service.start('batch', lambda: service.run_prepared_batch(dict(plan, failed_only=True), path),
                             output_directory=plan['output'], resume_path=path)

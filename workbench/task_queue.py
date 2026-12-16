"""Durable FIFO of independent mockup batches sharing the service's single worker."""
import threading
import time
import uuid
from pathlib import Path

import batch_recovery
from nas_export import batch_info


class TaskQueue:
    filename = 'task-queue.json'

    def __init__(self, service):
        self.service = service
        self.jobs = service._read(self.filename, [])
        self.contract_lock = threading.Lock()
        self.running = False
        self.held = False
        if any(job['status'] == 'running' for job in self.jobs):
            self._commit([dict(job, status='interrupted', message='软件已关闭，可继续本组。')
                          if job['status'] == 'running' else job for job in self.jobs])

    def _commit(self, jobs):
        # The service lock serializes writers. Publish in memory only after atomic replacement.
        self.service.save(self.filename, jobs)
        self.jobs = jobs

    def summary(self):
        deliveries = {entry['nas']['exportId']: entry['nas'] for entry in self.service.history if 'nas' in entry}
        failures = {}
        for entry in self.service.history:
            if entry.get('queue_id') and batch_recovery.production_entry(entry, allow_contract=True):
                failures.setdefault(entry['queue_id'], []).append(entry)
        jobs = []
        for job in self.jobs:
            if job['status'] == 'removed':
                continue
            row = {key: value for key, value in job.items() if key not in ('plan', 'contract')}
            entries = failures.get(job['id'], ())
            if entries and job['status'] in ('partial', 'failed', 'stopped', 'interrupted'):
                row['retryFailedCount'] = sum(entry['counts']['failed'] for entry in entries)
                row['failureSamples'] = [item for entry in entries for item in entry.get('failure_samples', ())][:5]
            if 'exportId' in row:
                nas = deliveries.get(row['exportId'])
                if nas is None:
                    saved = job.get('plan', {}).get('nas')
                    nas = (batch_info(saved) if saved else {'exportId': row['exportId']}) | {'status': 'queued'}
                row['nas'] = nas
                if row['status'] in ('done', 'interrupted') and nas.get('backgroundUpload'):
                    stage = nas['status']
                    if stage in ('staged','publishing','submitting','waiting_connection','upload_paused','settling_upload'):
                        row['status'] = 'uploading'
                    elif stage in ('transfer_failed','stopped','interrupted'):
                        row['status'] = 'delivery_stopped'
                    elif stage in ('ready','awaiting_result','read_error','waiting_for_images'):
                        row['status'] = 'done'
                if nas.get('sourceDirectory'):
                    row['output'] = str(Path(nas['shareRoot']) / 'incoming' / '成品' / nas['sourceDirectory'])
            if row.get('cloudId'):
                cloud = self.service.cloud.jobs.get(row['cloudId'])
                if cloud and row['status'] == 'done' and cloud['upload'] != 'ready':
                    row['status'] = 'uploading' if cloud['upload'] in ('waiting','running','retrying','assembling') else 'delivery_stopped'
            jobs.append(row)
        return dict(running=self.running, jobs=jobs)

    def add(self, data):
        service = self.service
        ident = str(uuid.UUID(data['request_id']))
        with service.lock:
            existing = next((job for job in self.jobs if job['id'] == ident), None)
            if existing:
                return {key: existing[key] for key in ('id', 'exportId', 'partCount', 'cloudId') if key in existing}
        plan = service.prepare_batch(data['ids'], data['input'], data.get('output', ''), data['settings'],
                                     data.get('limit', 0), data.get('scene_selection'), nas=data.get('nas'), cloud=data.get('cloud'),
                                     excluded_paths=data.get('excluded_paths'), name_overrides=data.get('name_overrides'))
        return self.add_prepared(plan, ident, auto_start=data.get('auto_start') is True)

    def add_prepared(self, plan, ident, *, auto_start=False, contract=None):
        service = self.service
        files = plan['files']
        job = dict(id=ident, status='pending', created=time.time(), templates=[t['name'] for t in plan['templates']],
                   input=plan['input'], output=plan['output'], count=len(files),
                   samples=[row[0] for row in files[:3]], format=plan['settings']['format'],
                   images=len(files) * sum(len(scenes) for _, scenes in plan['scene_numbers']),
                   plan=plan, results=[], message='')
        if contract:
            job.update(contract=contract, count=sum(map(len, plan['explicit']['products'])),
                       images=len(plan['explicit']['rows']))
        with service.nas.admission_lock:
            with service.lock:
                existing = next((j for j in self.jobs if j['id'] == ident), None)
                if existing:
                    if contract and existing.get('contract') != contract:
                        raise ValueError('request_id 与队列中的既有任务冲突')
                    return {key: existing[key] for key in ('id', 'exportId', 'partCount', 'cloudId') if key in existing}
                if service.shutting_down:
                    raise ValueError('工作台正在关闭，请重新打开后添加配对')
            nas = plan.get('nas')
            with service.nas.reserve_for_admission(nas), service.lock:
                if service.shutting_down:
                    raise ValueError('工作台正在关闭，请重新打开后添加配对')
                if nas:
                    job.update(exportId=nas['exportId'], output=str(service.nas.share / 'incoming' / '成品' / nas['sourceDirectory']))
                    if nas.get('partCount'):
                        job['partCount'] = nas['partCount']
                if 'cloud' in plan:
                    job.update(cloudId=plan['cloud']['exportId'], product=plan['cloud']['product'],
                               output=plan['cloud'].get('localOutput', plan['cloud']['groupLabel']))
                self._commit([*self.jobs, job])
                if auto_start and not self.held:
                    self.running = True
                    self._dispatch()
                return {key: job[key] for key in ('id', 'exportId', 'partCount', 'cloudId') if key in job}

    def command(self, action, ident=None):
        with self.service.lock:
            if self.service.batch_cleanup.queue_stopped(ident):
                raise ValueError('这组任务已移除，请查看最新队列')
            if action == 'start':
                if self.service.shutting_down:
                    raise ValueError('工作台正在关闭，队列已保存')
                if not self.running and not any(j['status'] == 'pending' for j in self.jobs):
                    raise ValueError('请先添加待运行的配对')
                self.running = True
                self.held = False
                self._dispatch()
            elif action == 'hold':
                self.running = False
                self.held = True
            elif action == 'retry_failed':
                self.service.idle_required()
                job = next((j for j in self.jobs if j['id'] == ident), None)
                if not job or job['status'] not in ('partial', 'failed', 'stopped', 'interrupted') or 'plan' not in job:
                    raise ValueError('这组任务没有可重跑的失败项')
                is_contract = bool(job.get('contract'))
                if is_contract and job.get('results_write_pending'):
                    import batch_contract
                    check = batch_contract.verify_completed_batch(
                        self.service, job['plan'], job=job, require_local_files=not job.get('exportId')
                    )
                    if not check['ok']:
                        raise ValueError('成品文件或产品账本不完整，请重试恢复：' + '；'.join(check['reasons'][:3]))
                    manifest_kwargs = dict(assume_render='done', assume_message='')
                    cloud_id = job.get('cloudId')
                    cloud_job = self.service.cloud.jobs.get(cloud_id) if cloud_id else None
                    if cloud_job is not None:
                        from cloud_export import receipt_links
                        cloud_folder = self.service.cloud.root / cloud_id
                        if not (cloud_folder / 'urls.json').is_file():
                            raise ValueError('云图正式回执 urls.json 缺失，请重新重试上传交付')
                        try:
                            receipt_links(
                                cloud_folder,
                                {'exportId': cloud_id, 'rows': job['plan']['explicit']['rows']},
                                self.service.cloud.api,
                                image_origins=getattr(self.service.cloud, 'image_origins', None),
                            )
                        except (ValueError, OSError, KeyError, TypeError) as exc:
                            raise ValueError(f'云图正式回执校验失败，请重新重试上传交付：{exc}') from exc
                        skip_excel = bool(cloud_job.get('skipExcelExport'))
                        workbook = None if skip_excel else cloud_job.get(
                            'workbookPath', str(cloud_folder / '产品图片链接.xlsx')
                        )
                        if not skip_excel:
                            try:
                                wb_path = Path(workbook) if isinstance(workbook, str) and workbook else None
                                if wb_path is None or not wb_path.is_file() or wb_path.is_symlink():
                                    raise ValueError('Excel 链接表文件缺失，请通过重试重新生成后再结单')
                            except (OSError, ValueError) as exc:
                                if isinstance(exc, ValueError) and 'Excel' in str(exc):
                                    raise
                                raise ValueError('Excel 链接表路径无效，请通过重试重新生成后再结单') from exc
                        manifest_kwargs.update(
                            assume_upload='ready',
                            assume_workbook=workbook,
                            assume_confirmed=job['images'],
                        )
                    batch_contract.write_results_manifest(self.service, ident, **manifest_kwargs)
                    if cloud_job is not None:
                        skip_excel = bool(cloud_job.get('skipExcelExport'))
                        self.service.cloud.update(
                            cloud_id,
                            upload='ready',
                            deliveryStage='receipt' if skip_excel else 'excel',
                            retryAttempt=0,
                            retryAt=None,
                            message='',
                            confirmed=job['images'],
                            completeSets=job['count'],
                            partialSets=0,
                            refreshContractResults=False,
                        )
                    jobs = list(self.jobs)
                    index = next(i for i, j in enumerate(jobs) if j['id'] == ident)
                    recovered = dict(job, status='done', message='')
                    done_progress = dict(
                        rendered_count=job['images'],
                        rendered_sets=job['count'],
                        failed_count=0,
                        failed_set_count=0,
                        complete_count=job['images'],
                        complete_set_count=job['count'],
                        confirmed_count=job['images'],
                        verified=True,
                    )
                    if 'task_id' in job.get('contract_progress', {}):
                        done_progress['task_id'] = job['contract_progress']['task_id']
                    recovered['contract_progress'] = done_progress
                    recovered.pop('results_write_pending', None)
                    recovered.pop('results_refresh_required', None)
                    recovered.pop('plan', None)
                    jobs[index] = recovered
                    self._commit(jobs)
                    return {'ok': True, 'status': 'done'}
                if (job.get('exportId') or
                        not any(e.get('queue_id') == ident and batch_recovery.production_entry(e, allow_contract=is_contract)
                                for e in self.service.history)):
                    raise ValueError('这组任务没有可单独重跑的失败项')
                if job.get('cloudId'):
                    batch_recovery.check_cloud(self.service, job['cloudId'])
                return self._start_job(job, failed_only=True)
            else:
                self._change_job(action, ident)
        return {'ok': True}

    def _change_job(self, action, ident):
        jobs = list(self.jobs)
        index = next((i for i, job in enumerate(jobs) if job['id'] == ident), None)
        if index is None:
            raise ValueError('这组任务已移除，请查看最新队列')
        job = jobs[index]
        if job['status'] == 'removed':
            raise ValueError('这组任务已移除，请查看最新队列')
        if job['status'] == 'running':
            raise ValueError('这组任务已经开始运行')
        if action == 'remove':
            cloud_id = job.get('cloudId')
            if cloud_id:
                cloud = self.service.cloud
                if (cloud_id == cloud.active or cloud_id in cloud.waiting
                        or cloud_id in cloud.retry_timers
                        or cloud.jobs.get(cloud_id, {}).get('upload') == 'retrying'):
                    raise ValueError('请先暂停或完成本批云图上传')
            if job.get('exportId') and (job['exportId'] in self.service.nas.pending_uploads
                                        or job['exportId'] == self.service.nas.active_upload):
                raise ValueError('请先停止或完成本批上传，再移除记录')
            if 'contract' in job:
                jobs[index] = {k: v for k, v in job.items() if k != 'plan'} | {'status': 'removed'}
            else:
                jobs.pop(index)
        elif action == 'pause_pending' and job['status'] == 'pending' and job.get('contract'):
            jobs[index] = dict(job, status='stopped', paused_pending=True, message='已暂停本组。')
        elif action == 'retry' and job['status'] in ('failed', 'partial', 'stopped', 'interrupted'):
            jobs.pop(index)
            job = dict(job, status='pending', message='')
            job.pop('paused_pending', None)
            jobs.append(job)
        elif action in ('up', 'down') and job['status'] == 'pending':
            pending = [i for i, item in enumerate(jobs) if item['status'] == 'pending']
            target = pending.index(index) + (-1 if action == 'up' else 1)
            if not 0 <= target < len(pending):
                raise ValueError('已到达队列边界')
            other = pending[target]
            jobs[index], jobs[other] = jobs[other], jobs[index]
        else:
            raise ValueError('当前队列状态不支持这个操作')
        self._commit(jobs)
        if not any(j['status'] in ('running', 'pending') for j in jobs):
            self.running = False

    def _dispatch(self):
        if not self.running or self.service.control is not None:
            return
        job = next((j for j in self.jobs if j['status'] == 'pending'
                    and not self.service.batch_cleanup.queue_stopped(j['id'])), None)
        if job is None:
            self.running = False
            return
        self._start_job(job)

    def _start_job(self, job, *, failed_only=False):
        reserved = False
        try:
            running_job = dict(job, status='running')
            had_write_pending = bool(running_job.pop('results_write_pending', None))
            if had_write_pending:
                running_job['results_refresh_required'] = True
            self._commit([running_job if j is job else j for j in self.jobs])
            reserved = True
            if job.get('contract') and (failed_only or had_write_pending or running_job.get('results_refresh_required')):
                if failed_only:
                    (self.service.root / 'automation-batches' / job['id'] / 'results.json').unlink(missing_ok=True)
                if job.get('cloudId') and job['cloudId'] in self.service.cloud.jobs:
                    self.service.cloud.update(job['cloudId'], refreshContractResults=True)
            plan = dict(job['plan'], failed_only=True) if failed_only else job['plan']
            return self.service.start('batch', lambda: self.service.run_prepared_batch(plan), queue_id=job['id'],
                               nas_id=job.get('exportId'), cloud_id=job.get('cloudId'),
                               output_directory=None if job.get('exportId') or job.get('cloudId') else job['output'],
                               failed_only=failed_only)
        except Exception:
            self.running = False
            if reserved:
                self._commit([job if j['id'] == job['id'] else j for j in self.jobs])
            raise

    def finished(self, ident, stopped):
        # Called under the worker lock before another request can take the renderer.
        if stopped:
            self.running = False
            self.held = True
        if ident:
            task = self.service.task
            jobs = list(self.jobs)
            index = next(i for i, job in enumerate(jobs) if job['id'] == ident)
            previous = jobs[index]
            entries = [entry for entry in self.service.history if entry.get('queue_id') == ident]
            failures = sum(entry.get('counts', {}).get('failed', 0) for entry in entries)
            attempted = failures + sum(entry.get('counts', {}).get('success', 0) for entry in entries)
            is_contract = bool(previous.get('contract')) and not previous.get('exportId')
            missing_local = (not any(previous.get(key) for key in ('contract','cloudId','exportId')) and
                             attempted < previous['count'] * len(previous['templates']))
            missing_contract = is_contract and attempted < previous['count']
            if is_contract and not missing_contract and not failures and not stopped and not task['error']:
                stale = [entry for entry in entries if entry.get('status') in ('已停止', '处理中断')]
                if stale:
                    for entry in stale:
                        entry['status'] = '已完成'
                    self.service.save('history.json', self.service.history)
            status = 'done'
            message = ''
            if task['error']:
                status, message = 'failed', task['error']
            elif stopped:
                status, message = 'stopped', '已保存进度，可继续本组。'
            elif missing_local or missing_contract or any(entry.get('status') in ('已停止', '处理中断') for entry in entries):
                status, message = 'stopped', '进度已保存，仍有未处理的印花，可继续本组。'
            elif failures:
                status = 'partial' if any(e.get('counts', {}).get('success') for e in entries) else 'failed'
                message = f'{failures} 项处理失败，详情见输出文件夹中的处理记录。'
            job = dict(previous, status=status, message=message,
                       results=list(dict.fromkeys(entry['output'] if entry.get('kind') == 'nas_batch' else entry['path']
                                                  for entry in reversed(entries))))
            job.pop('results_write_pending', None)
            progress = task.get('contract_progress', {})
            if job.get('contract') and progress.get('task_id') == task['task_id']:
                job['contract_progress'] = {k: progress[k] for k in
                                            ('task_id', 'rendered_count', 'rendered_sets', 'failed_count', 'failed_set_count')
                                            if k in progress}
            def _verified_progress(check_result):
                summary_progress = dict(
                    task_id=task['task_id'],
                    rendered_count=check_result['rendered_count'],
                    rendered_sets=check_result['rendered_sets'],
                    failed_count=check_result['failed_count'],
                    failed_set_count=check_result['failed_set_count'],
                    verified=True,
                )
                for key in ('complete_count', 'complete_set_count', 'confirmed_count'):
                    if key in check_result:
                        summary_progress[key] = check_result[key]
                return summary_progress

            if job.get('contract') and status in ('done', 'partial', 'failed') and 'plan' in job:
                import batch_contract
                check = batch_contract.verify_completed_batch(
                    self.service, job['plan'], job=job,
                    require_local_files=not job.get('exportId'),
                    missing_error=message if status == 'failed' and message else None,
                )
                if status == 'done' and not check['ok']:
                    status = 'partial' if check['rendered_sets'] else 'failed'
                    message = '成品文件或产品账本不完整，请重试恢复：' + '；'.join(check['reasons'][:3])
                    job['status'] = status
                    job['message'] = message
                    job['results_refresh_required'] = True
                    job['contract_progress'] = _verified_progress(check)
                elif status in ('partial', 'failed'):
                    if task.get('failed_only'):
                        job['results_refresh_required'] = True
                    job['contract_progress'] = _verified_progress(check)
            should_write_manifest = bool(
                job.get('contract') and status == 'done'
                and (task.get('failed_only') or previous.get('results_write_pending')
                     or previous.get('results_refresh_required'))
            )
            if should_write_manifest:
                if job.get('cloudId'):
                    cloud_job = self.service.cloud.jobs.get(job['cloudId'])
                    if cloud_job is not None:
                        if cloud_job.get('upload') == 'ready':
                            import batch_contract
                            try:
                                batch_contract.write_results_manifest(self.service, ident, assume_render='done', assume_message='')
                            except (OSError, ValueError) as exc:
                                status = 'failed'
                                msg = f'批次结果清单 results.json 写入失败，请解除占用或核对成品后重试：{exc}'
                                job['status'] = status
                                job['message'] = msg
                                job['results_write_pending'] = True
                                job['results_refresh_required'] = True
                                self.service.cloud.update(
                                    job['cloudId'],
                                    upload='failed',
                                    deliveryStage='manifest',
                                    refreshContractResults=True,
                                    retryAt=None,
                                    message=msg,
                                )
                                check = batch_contract.verify_completed_batch(
                                    self.service, job['plan'], job=job,
                                    require_local_files=True,
                                    missing_error=msg,
                                )
                                job['contract_progress'] = _verified_progress(check)
                        else:
                            self.service.cloud.update(job['cloudId'], refreshContractResults=True)
                elif not job.get('exportId'):
                    import batch_contract
                    try:
                        batch_contract.write_results_manifest(self.service, ident, assume_render='done', assume_message='')
                    except (OSError, ValueError) as exc:
                        status = 'failed'
                        msg = f'批次结果清单 results.json 写入失败，请解除占用或核对成品后重试：{exc}'
                        job['status'] = status
                        job['message'] = msg
                        job['results_write_pending'] = True
                        job['results_refresh_required'] = True
                        check = batch_contract.verify_completed_batch(
                            self.service, job['plan'], job=job,
                            require_local_files=True,
                            missing_error=msg,
                        )
                        job['contract_progress'] = _verified_progress(check)
            if job.get('exportId') and job['results']:
                job['output'] = job['results'][-1]
            if status == 'done':
                if job.get('contract'):
                    done_progress = dict(
                        task_id=task['task_id'],
                        rendered_count=job['images'],
                        rendered_sets=job['count'],
                        failed_count=0,
                        failed_set_count=0,
                    )
                    if not job.get('cloudId') and not job.get('exportId'):
                        done_progress.update(
                            complete_count=job['images'],
                            complete_set_count=job['count'],
                            confirmed_count=0,
                            verified=True,
                        )
                    job['contract_progress'] = done_progress
                job.pop('results_refresh_required', None)
                job.pop('plan', None)
            jobs[index] = job
            try:
                self._commit(jobs)
            except OSError:
                # On restart the durable 'running' reservation also recovers as interrupted.
                self.jobs[index] = dict(self.jobs[index], status='interrupted', results=job['results'],
                                        message='队列进度未能写入磁盘，可重新排队检查并续跑。')
                raise
        self._dispatch()

"""Persistent manifest-based batch admission and publication results."""
import copy
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import uuid

import catalog
import compatibility
import engine
from export_naming import plan_explicit_outputs
from service import DEFAULTS


PLAN_ID = re.compile(r'[a-f0-9]{64}')
BATCH_NAMESPACE = uuid.UUID('fecae800-9310-49de-b887-d897dcdb01e4')
EXPORT_MODES = {'cloud': '边套边传', 'local': '先套后传'}
EXPORT_MODE_ERROR = '请选择边套边传（cloud）或先套后传（local）'
PASSTHROUGH_FIELDS = ('artwork_id', 'variant_id')
_UNSET = object()
RENDER_SETTINGS = {'width', 'height', 'ppi', 'quality', 'trim', 'fit_policy', 'brightness', 'fit',
                   'orientation', 'rotation', 'scale', 'offset_x', 'offset_y', 'artwork_placements', 'format',
                   'artwork_scene_placements', 'acrylic', 'acrylic_width', 'match_hanging', 'attachment_points', 'stake_point',
                   'engine_mode', 'performance_mode'}


def _read(path):
    return json.loads(path.read_text(encoding='utf-8-sig'))


def _stored_plan(service, plan_id):
    if not isinstance(plan_id, str) or not PLAN_ID.fullmatch(plan_id):
        raise ValueError('plan_id 无效')
    return _read(service.root / 'automation-plans' / (plan_id + '.json'))


def _entries(value, label):
    if not isinstance(value, list) or not value or any(not isinstance(row, dict) for row in value):
        raise ValueError(f'{label} 必须是非空对象列表')
    return value


def _required_text(value, label):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f'{label} 必须是非空字符串')
    return value


def _path(value, base, label):
    return (base / _required_text(value, label)).resolve()


def _fingerprint(path, expected, label):
    if not isinstance(expected, str) or not PLAN_ID.fullmatch(expected.lower()):
        raise ValueError(f'{label} SHA-256 无效：{path}')
    try:
        details = catalog.fingerprint(path)
    except (OSError, ValueError) as exc:
        raise ValueError(f'{label} 无法读取或正在变化：{path}') from exc
    if details['sha256'] != expected.lower():
        raise ValueError(f'{label} SHA-256 已变化：{path}')
    return details


def _templates(service, selections, mode):
    templates, scene_numbers, versions = [], [], {}
    with service.lock:
        for item in _entries(selections, 'templates'):
            ident = _required_text(item.get('template_id'), 'template_id')
            if ident in versions:
                raise ValueError(f'模板重复：{ident}')
            template = copy.deepcopy(service.find(ident))
            expected = item.get('sha256')
            if not isinstance(expected, str) or expected.lower() != template['digest']:
                raise ValueError(f'模板 SHA-256 与模板库记录不同：{template["path"]}')
            versions[ident] = compatibility.key(template)
            scene_map, used_slots = {}, set()
            for scene in _entries(item.get('scenes'), 'scenes'):
                scene_id, slot = _required_text(scene.get('scene_id'), 'scene_id'), scene.get('slot')
                if (type(slot) is not int or slot < 1 or (mode != 'local' and slot > 9)
                        or scene_id in scene_map or slot in used_slots):
                    raise ValueError(f'模板 {ident} 的场景或图位无效或重复：{scene_id} / {slot}')
                scene_map[scene_id] = slot
                used_slots.add(slot)
            if not scene_map.keys() <= {s['id'] for s in template['scenes'] if s['mode'] != 'skip'}:
                unknown = sorted(scene_map.keys() - {s['id'] for s in template['scenes'] if s['mode'] != 'skip'})
                raise ValueError(f'模板 {ident} 的场景不存在或已跳过：{", ".join(unknown)}')
            template['scenes'] = catalog.updated_scenes(template, template['scenes'])
            selected_slots = []
            for scene in template['scenes']:
                if scene['id'] in scene_map:
                    scene['platform_slot'] = scene_map[scene['id']]
                    selected_slots.append(scene['platform_slot'])
                else:
                    scene['mode'] = 'skip'
            compatibility.require(template)
            templates.append(template)
            scene_numbers.append([template['name'], selected_slots])
    return templates, scene_numbers, versions


def _artworks(rows, base, template_ids):
    result = []
    for row in _entries(rows, 'artworks'):
        path = _path(row.get('path'), base, '印花路径')
        if path.suffix.lower() not in engine.EXTENSIONS:
            raise ValueError(f'印花格式不支持：{path}')
        ident = _required_text(row.get('template_id'), 'template_id')
        if ident not in template_ids:
            raise ValueError(f'印花 {path} 指定的模板不在本批：{ident}')
        item = dict(path=path.as_posix(), template_id=ident, sku=_required_text(row.get('sku'), 'SKU'),
                    sha256=_required_text(row.get('sha256'), '印花 SHA-256').lower())
        for field in PASSTHROUGH_FIELDS:
            if field in row and row[field] is not None:
                item[field] = _required_text(row[field], field)
        result.append(item)
    return result


def _export(service, value, base):
    if not isinstance(value, dict) or not isinstance(value.get('mode'), str) or value['mode'] not in EXPORT_MODES:
        raise ValueError(EXPORT_MODE_ERROR)
    if unknown := set(value) - {'mode', 'output', 'format', 'settings', 'product', 'skip_excel_export'}:
        raise ValueError('export 含有不支持的字段：' + '、'.join(sorted(unknown)))
    skip_excel = value.get('skip_excel_export', False)
    if type(skip_excel) is not bool:
        raise ValueError('export.skip_excel_export 须为布尔值')
    mode = value['mode']
    settings = value.get('settings', {})
    if not isinstance(settings, dict):
        raise ValueError('export.settings 须为对象')
    if unknown := set(settings) - RENDER_SETTINGS:
        raise ValueError('export.settings 含有不支持的字段：' + '、'.join(sorted(unknown)))
    file_format = value.get('format', settings.get('format', 'jpg'))
    if mode == 'cloud' and file_format != 'jpg':
        raise ValueError('边套边传须使用 JPG')
    settings = engine.settings_checked({k: v for k, v in DEFAULTS['settings'].items() if k in RENDER_SETTINGS}
                                       | settings | {'format': file_format, 'input_layout': 'flat'})
    output = service.output_directory(_path(value.get('output'), base, '输出目录'))
    if mode == 'cloud' and (output == service.root or service.root in output.parents):
        raise ValueError('请选择工作台数据目录之外的成品文件夹')
    return mode, str(output), settings, skip_excel


def verify_inputs(plan, *, refresh=False, only_templates=None, only_artworks=None):
    explicit = plan['explicit']
    for template in plan['templates']:
        if only_templates is not None and template['id'] not in only_templates:
            continue
        _fingerprint(template['path'], template['digest'], '模板')
    files = []
    for path, digest in explicit['digests'].items():
        if only_artworks is not None and path not in only_artworks:
            continue
        item = _fingerprint(path, digest, '印花')
        files.append([path, item['bytes'], item['mtime']])
    if refresh:
        plan['files'] = files


def failed_retry_targets(service, plan):
    import batch_recovery
    explicit = plan['explicit']
    batch_id = explicit.get('batch_id')
    cloud_id = plan.get('cloud', {}).get('exportId')
    with service.lock:
        entries = [
            entry for entry in service.history
            if ((batch_id and entry.get('queue_id') == batch_id)
                or (cloud_id and entry.get('cloudId') == cloud_id))
            and batch_recovery.production_entry(entry, allow_contract=True)
        ]
    if not entries:
        raise ValueError('本批没有可重跑的失败项')
    failed_templates = set()
    failed_artworks = set()
    for entry in entries:
        directory = batch_recovery.checked_directory(entry)
        state = batch_recovery.stored_state(directory)
        failed_keys = {key for key, rec in state.get('records', {}).items() if rec.get('status') == '失败'}
        if failed_keys:
            failed_templates.update(entry.get('template_ids', ()))
            failed_artworks.update(failed_keys)
    if not failed_artworks:
        raise ValueError('本批没有可重跑的失败项')
    return failed_templates, failed_artworks


def plan_batch(service, manifest_path):
    source = Path(manifest_path).resolve()
    value = _read(source)
    if not isinstance(value, dict):
        raise ValueError('批次清单须为 JSON 对象')
    export = value.get('export')
    mode, output, settings, skip_excel = _export(service, export, source.parent)
    templates, scenes, versions = _templates(service, value.get('templates'), mode)
    artworks = _artworks(value.get('artworks'), source.parent, versions)
    digests = {}
    for artwork in artworks:
        if digests.setdefault(artwork['path'], artwork['sha256']) != artwork['sha256']:
            raise ValueError(f'相同印花路径使用了不同 SHA-256：{artwork["path"]}')
    products, rows = plan_explicit_outputs(templates, artworks, settings['format'], engine.safe_name,
                                           delivery=mode != 'local')
    explicit = dict(products=products, rows=rows, digests=digests, versions=versions, mode=mode)
    if skip_excel:
        explicit['skip_excel_export'] = True
    plan = dict(templates=templates, input=str(source.parent), output=output, settings=settings, limit=0,
                scene_selection={}, scene_numbers=scenes, flat_plans=None,
                explicit=explicit)
    verify_inputs(plan, refresh=True)
    files = [(Path(path), size, stamp) for path, size, stamp in plan['files']]
    if mode == 'cloud':
        cloud_options = {k: export[k] for k in ('product',) if k in export}
        if skip_excel:
            cloud_options['skip_excel_export'] = True
        plan['cloud'] = service.cloud.prepare(cloud_options, plan, files, persistent=True)
    identity_settings = {k: v for k, v in settings.items() if k not in ('engine_mode', 'performance_mode')}
    identity = dict(output=output, settings=identity_settings, rows=rows, versions=versions, digests=digests,
                    templates=[(t['id'], t['path'], t['digest']) for t in templates], mode=mode,
                    destination={k: v for k, v in plan.get(mode, {}).items() if k not in ('exportId', 'batchId', 'rows')})
    if skip_excel and mode != 'cloud':
        identity['skip_excel_export'] = True
    plan_id = hashlib.sha256(json.dumps(identity, sort_keys=True, ensure_ascii=False, allow_nan=False).encode()).hexdigest()
    directory = service.root / 'automation-plans'
    with service.lock:
        directory.mkdir(exist_ok=True)
        target = directory / (plan_id + '.json')
        if not target.is_file():
            engine.write_json(target, plan)
    issues = [dict(template_id=t['id'], message=warning) for t in templates
              for warning in (compatibility.current(t) or {}).get('warnings', [])]
    examples = [_base_row(row) for row in rows[:8]]
    return dict(plan_id=plan_id, set_count=sum(map(len, products)), image_count=len(rows), examples=examples, issues=issues)


def _job(service, batch_id):
    with service.lock:
        return next((job for job in service.queue.jobs if job['id'] == batch_id and job.get('contract')), None)


def submit_batch(service, plan_id, request_id):
    request_id = _required_text(request_id, 'request_id')
    if len(request_id) > 256:
        raise ValueError('request_id 最多 256 个字符')
    batch_id = str(uuid.uuid5(BATCH_NAMESPACE, request_id))
    with service.queue.contract_lock:
        existing = _job(service, batch_id)
        if existing:
            if existing['contract'] != {'plan_id': plan_id, 'request_id': request_id}:
                raise ValueError('request_id 已用于其他批次计划')
            return dict(batch_id=batch_id, status=existing['status'])
        plan = _stored_plan(service, plan_id)
        if 'nas' in plan or plan['explicit']['mode'] not in EXPORT_MODES:
            raise ValueError(EXPORT_MODE_ERROR)
        with service.lock:
            for template in plan['templates']:
                current = service.find(template['id'])
                if current['path'] != template['path'] or compatibility.key(current) != plan['explicit']['versions'][template['id']]:
                    raise ValueError(f'模板场景或文件已变化，请重新预检：{template["path"]}')
        verify_inputs(plan, refresh=True)
        plan['explicit']['batch_id'] = batch_id
        # A fresh delivery identity belongs to this submission, even if two requests use the same plan.
        if 'cloud' in plan:
            plan['cloud']['exportId'] = uuid.uuid4().hex
            plan['cloud']['batchId'] = str(uuid.uuid4())
        service.queue.add_prepared(plan, batch_id, auto_start=True, contract=dict(plan_id=plan_id, request_id=request_id))
        job = _job(service, batch_id)
        return dict(batch_id=batch_id, status=job['status'])


def template_files(plan, index):
    products = plan['explicit']['products'][index]
    return [(Path(path), size, stamp) for path, size, stamp in plan['files'] if path in products]


def _batch_directory(service, batch_id):
    return service.root / 'automation-batches' / batch_id


def _product_files_present(files, expected_len):
    if not isinstance(files, list) or len(files) != expected_len:
        return False
    for entry in files:
        if not isinstance(entry, dict) or not entry.get('sha256'):
            return False
        local_path = entry.get('local_path')
        if local_path is not None:
            try:
                if not Path(local_path).is_file():
                    return False
            except OSError:
                return False
    return True


def verify_completed_batch(service, plan, *, require_local_files=True):
    import parallel_batch
    explicit = plan['explicit']
    batch_id = explicit['batch_id']
    folder = _batch_directory(service, batch_id) / 'products'
    rendered_count = rendered_sets = failed_count = failed_set_count = 0
    reasons = []
    for group in explicit['products']:
        for product in group.values():
            number = product['number']
            expected_len = len(product['files'])
            sku = product['folder']
            try:
                with service.lock:
                    result = _read(folder / f'{number}.json')
            except (FileNotFoundError, OSError, ValueError):
                failed_count += expected_len
                failed_set_count += 1
                reasons.append(f'缺少产品账本 products/{number}.json（SKU {sku}）')
                continue
            files = result.get('files')
            if result.get('error') or not isinstance(files, list) or len(files) != expected_len:
                failed_count += expected_len
                failed_set_count += 1
                reasons.append(f'产品账本不完整 products/{number}.json（SKU {sku}）')
                continue
            product_ok = True
            for entry in files:
                if not isinstance(entry, dict) or not isinstance(entry.get('sha256'), str) or not entry['sha256']:
                    product_ok = False
                    reasons.append(f'产品账本缺少校验值 products/{number}.json（SKU {sku}）')
                    break
                local_path = entry.get('local_path')
                if require_local_files:
                    if not isinstance(local_path, str) or not local_path:
                        product_ok = False
                        reasons.append(f'产品账本缺少本地路径 products/{number}.json（SKU {sku}）')
                        break
                    target = Path(local_path)
                    try:
                        if not target.is_file() or parallel_batch.sha256(target) != entry['sha256']:
                            product_ok = False
                            reasons.append(f'已成功成品文件缺失或校验失败：{target.name}（SKU {sku}）')
                            break
                    except OSError:
                        product_ok = False
                        reasons.append(f'已成功成品文件无法读取：{target.name}（SKU {sku}）')
                        break
            if product_ok:
                rendered_count += expected_len
                rendered_sets += 1
            else:
                failed_count += expected_len
                failed_set_count += 1
    return dict(
        ok=not reasons,
        reasons=reasons,
        rendered_count=rendered_count,
        rendered_sets=rendered_sets,
        failed_count=failed_count,
        failed_set_count=failed_set_count,
    )


def init_retry_progress(service, plan):
    explicit = plan['explicit']
    folder = _batch_directory(service, explicit['batch_id']) / 'products'
    states = {}
    rendered_count = rendered_sets = failed_count = failed_set_count = 0
    for group in explicit['products']:
        for product in group.values():
            number = product['number']
            size = len(product['files'])
            try:
                result = _read(folder / f'{number}.json')
            except (FileNotFoundError, OSError, ValueError):
                result = None
            if result and not result.get('error') and _product_files_present(result.get('files'), size):
                states[number] = ('ok', size)
                rendered_count += size
                rendered_sets += 1
            elif result and result.get('error'):
                states[number] = ('fail', size)
                failed_count += size
                failed_set_count += 1
    with service.lock:
        service.task['contract_progress'] = dict(
            task_id=service.task['task_id'],
            rendered_count=rendered_count,
            rendered_sets=rendered_sets,
            failed_count=failed_count,
            failed_set_count=failed_set_count,
        )
    return states


def render_options(service, plan, index, directory, *, staged=False, retry_states=None):
    explicit = plan['explicit']
    products = explicit['products'][index]
    folder = _batch_directory(service, explicit['batch_id']) / 'products'
    folder.mkdir(parents=True, exist_ok=True)

    def completed(key, record):
        root = directory()
        product = products[key]
        result = dict(error=record.get('error', ''), files=[])
        for field in PASSTHROUGH_FIELDS:
            if field in product:
                result[field] = product[field]
        if record['status'] == '成功':
            result['files'] = [dict(local_path=str(root / name) if not staged else None,
                                    sha256=record['sha256'][name]) for name in record['outputs']]
        with service.lock:
            # Windows readers cannot open a result during its atomic replacement.
            engine.write_json(folder / f'{product["number"]}.json', result)
            task_id = service.task['task_id']
            progress = service.task.get('contract_progress', {})
            if progress.get('task_id') != task_id:
                progress = dict(task_id=task_id, rendered_count=0, rendered_sets=0, failed_count=0, failed_set_count=0)
                service.task['contract_progress'] = progress
            if retry_states is not None:
                prev = retry_states.get(product['number'])
                if prev is not None:
                    if prev[0] == 'ok':
                        progress['rendered_count'] -= prev[1]
                        progress['rendered_sets'] -= 1
                    elif prev[0] == 'fail':
                        progress['failed_count'] -= prev[1]
                        progress['failed_set_count'] -= 1
                new_state = ('ok', len(result['files'])) if result['files'] else ('fail', len(product['files']))
                retry_states[product['number']] = new_state
                if new_state[0] == 'ok':
                    progress['rendered_count'] += new_state[1]
                    progress['rendered_sets'] += 1
                else:
                    progress['failed_count'] += new_state[1]
                    progress['failed_set_count'] += 1
            elif result['files']:
                progress['rendered_count'] += len(result['files'])
                progress['rendered_sets'] += 1
            else:
                progress['failed_count'] += len(product['files'])
                progress['failed_set_count'] += 1

    return dict(plans=products, digests={key: explicit['digests'][key] for key in products}, on_result=completed)


def _base_row(row):
    base = dict(sku=row['sku'], slot=row['slot'], scene_id=row['scene_id'], template_id=row['template_id'],
                source_path=str(Path(row['source'])), relative_path=row['file'])
    for field in PASSTHROUGH_FIELDS:
        if field in row:
            base[field] = row[field]
    return base


def _delivery(service, job, mode, rows):
    if mode == 'local':
        return None, {}, None, None, 0, ''
    if mode == 'cloud':
        ident = job['cloudId']
        with service.lock:
            status = dict(service.cloud.jobs.get(ident, {}))
        folder = service.cloud.root / ident
        upload = status.get('upload', 'waiting')
        links = {}
        if (folder / 'urls.json').is_file():
            from cloud_export import receipt_links
            try:
                items, urls = receipt_links(folder, {'exportId': ident, 'rows': rows}, service.cloud.api)
                links = {number: (items[number - 1]['sha256'], url) for number, url in urls.items()}
            except (ValueError, OSError, KeyError, TypeError) as exc:
                return 'failed', {}, None, None, 0, str(exc)
        elif (folder / 'cloud.sqlite3').is_file():
            from cloud_export import checkpoint_links
            try:
                links = checkpoint_links(folder, _read(folder / 'plan.json')['cloud'], service.cloud.api)
            except (sqlite3.Error, ValueError, OSError, KeyError, TypeError):
                # The uploader can still be opening or replacing its checkpoint.
                pass
        workbook = (None if status.get('skipExcelExport')
                    else status.get('workbookPath', str(folder / '产品图片链接.xlsx'))) if upload == 'ready' else None
        return upload, links, workbook, None, status.get('confirmed', 0), status.get('message', '')
    ident = job['exportId']
    with service.lock:
        exists = any(h.get('nas', {}).get('exportId') == ident for h in service.history)
    if not exists:
        return 'waiting', {}, None, None, 0, ''
    status = service.nas.status(ident, include_items=True)
    links = {item['file']: (item['sha256'], item['url']) for item in status.get('items', [])}
    delivered = status['status'] in ('submitting', 'awaiting_result', 'ready') or bool(links)
    destination = (Path(status['shareRoot']) / 'incoming' / '成品' / status['sourceDirectory']) if delivered else None
    return status['status'], links, status.get('workbook'), destination, status.get('writtenImageCount', 0), status.get('message', '')


def _render_status(job, live_task):
    if job.get('paused_pending'):
        return 'paused'
    if job['status'] == 'running' and live_task:
        return live_task['status']
    return job['status']


def _status(render, upload):
    if render != 'done' or upload in (None, 'ready'):
        return render
    if upload in ('failed', 'paused', 'interrupted', 'upload_paused', 'stopped', 'transfer_failed',
                  'request_conflict', 'verification_failed', 'read_error', 'invalid_request', 'batch_mismatch'):
        return 'delivery_stopped'
    return 'uploading'


def _summary(service, job, offset, limit):
    batch_id, image_count, set_count = job['id'], job['images'], job['count']
    with service.lock:
        task = service.task if service.task.get('queue_id') == batch_id else None
        render = _render_status(job, task)
        live = task.get('contract_progress', {}) if task else {}
        if not task or task.get('task_id') != live.get('task_id') or job['status'] != 'running':
            live = job.get('contract_progress', {})
        cloud = service.cloud.jobs.get(job.get('cloudId'), {})
        nas = next((h['nas'] for h in service.history if h.get('nas', {}).get('exportId') == job['exportId']), {}) if 'exportId' in job else {}
        generated = image_count if render == 'done' else live.get('rendered_count', 0)
        done_sets = set_count if render == 'done' else live.get('rendered_sets', 0)
        workbook = None
        upload = None
        message = ''
        confirmed = 0
        complete = generated
        if 'cloudId' in job:
            upload = cloud.get('upload', 'waiting')
            generated = max(generated, cloud.get('generated', 0))
            done_sets, complete = cloud.get('completeSets', 0), cloud.get('confirmed', 0)
            confirmed, message = complete, cloud.get('message', '')
            if upload == 'ready':
                workbook = (None if cloud.get('skipExcelExport')
                            else cloud.get('workbookPath', str(service.cloud.root / job['cloudId'] / '产品图片链接.xlsx')))
        elif 'exportId' in job:
            upload = nas.get('status', 'waiting')
            generated = max(generated, nas.get('localImageCount', 0))
            done_sets, complete = (set_count, image_count) if upload == 'ready' else (0, 0)
            confirmed, message = max(complete, nas.get('writtenImageCount', 0)), nas.get('message', '')
            workbook = nas.get('workbook') if upload == 'ready' else None
        status = _status(render, upload)
        failed_count = live.get('failed_count', 0)
        failed_sets = live.get('failed_set_count', 0)
        if render == 'failed' and not generated and job['message']:
            failed_count, failed_sets = image_count, set_count
        processed = task['progress'] if task and job['status'] == 'running' else set_count if render == 'done' else done_sets + failed_sets
    manifest = _batch_directory(service, batch_id) / 'results.json'
    ready = status == 'done' and complete == image_count
    manifest_available = manifest.is_file()
    return dict(schema_version=1, batch_id=batch_id, status=status, render=render, upload=upload,
                set_count=set_count, image_count=image_count, rendered_count=generated, confirmed_count=confirmed,
                complete_count=complete, complete_set_count=done_sets, failed_count=failed_count, failed_set_count=failed_sets,
                ready_to_fill=ready, message=job['message'] or message, workbook_path=workbook,
                manifest_path=str(manifest) if manifest_available else None,
                manifest_requires_detail=ready and not manifest_available,
                render_progress=dict(processed_sets=processed, total_sets=set_count), results=[],
                offset=offset, limit=limit, total=image_count, summary_only=True)


def _build_batch_detail(service, job, *, assume_render=None, assume_upload=None,
                        assume_workbook=_UNSET, assume_confirmed=None, assume_message=_UNSET):
    batch_id = job['id']
    with service.lock:
        task = service.task if service.task.get('queue_id') == batch_id else None
        render = assume_render if assume_render is not None else _render_status(job, task)
    plan = _stored_plan(service, job['contract']['plan_id'])
    explicit = plan['explicit']
    rows = explicit['rows']
    folder = _batch_directory(service, batch_id)
    upload, links, workbook, destination, confirmed, delivery_message = _delivery(service, job, explicit['mode'], rows)
    if assume_upload is not None:
        upload = assume_upload
    if assume_workbook is not _UNSET:
        workbook = assume_workbook
    if assume_confirmed is not None:
        confirmed = assume_confirmed
    items = []
    completed_sets = failed_sets = 0
    for group in explicit['products']:
        for product in group.values():
            first = product['number']
            expected_len = len(product['files'])
            try:
                with service.lock:
                    result = _read(folder / 'products' / f'{first}.json')
            except FileNotFoundError:
                result = dict(error=job['message'] if job['status'] == 'failed' else '', files=[])
            product_files = result.get('files') if isinstance(result.get('files'), list) and len(result.get('files')) == expected_len else []
            product_items = []
            product_has_error = bool(result.get('error'))
            for offset_in_product, row in enumerate(rows[first-1:first-1+expected_len]):
                file = dict(product_files[offset_in_product]) if product_files else dict(local_path=None, sha256=None)
                file_error = result.get('error') or None
                local_path = file.get('local_path')
                if local_path is not None:
                    try:
                        if not Path(local_path).is_file():
                            file = dict(local_path=None, sha256=None)
                            file_error = file_error or '成品文件缺失'
                            product_has_error = True
                    except OSError:
                        file = dict(local_path=None, sha256=None)
                        file_error = file_error or '成品文件无法读取'
                        product_has_error = True
                receipt_key = first + offset_in_product if explicit['mode'] == 'cloud' else row['file']
                receipt = links.get(receipt_key)
                url = receipt[1] if receipt and receipt[0] == file['sha256'] else None
                item = _base_row(row) | file | dict(url=url, error=file_error)
                if destination and file['sha256']:
                    item['nas_path'] = str(destination / row['file'])
                product_items.append(item)
            items.extend(product_items)
            if all(item['url'] if upload is not None else item['sha256'] for item in product_items):
                completed_sets += 1
            if product_has_error:
                failed_sets += 1
    rendered = sum(bool(item['sha256']) for item in items)
    complete = sum(bool(item['url']) for item in items) if upload is not None else rendered
    failed = sum(bool(item['error']) for item in items)
    status = _status(render, upload)
    final_message = (job['message'] or delivery_message) if assume_message is _UNSET else assume_message
    details = dict(schema_version=1, batch_id=batch_id, status=status, render=render, upload=upload,
                   set_count=sum(map(len, explicit['products'])), image_count=len(rows), rendered_count=rendered,
                   confirmed_count=max(complete, confirmed) if upload is not None else 0, complete_count=complete,
                   complete_set_count=completed_sets, failed_count=failed, failed_set_count=failed_sets,
                   ready_to_fill=status == 'done' and complete == len(rows),
                   message=final_message, workbook_path=workbook)
    return folder, details, items


def get_batch(service, batch_id, offset=0, limit=50, summary_only=False):
    if type(offset) is not int or type(limit) is not int or offset < 0 or not 1 <= limit <= 200:
        raise ValueError('offset 须为非负整数，limit 须为 1–200 的整数')
    if type(summary_only) is not bool:
        raise ValueError('summary_only 须为布尔值')
    # The worker replaces the queue row on completion. Take its status and
    # diagnostic from one instant before reading potentially slow result files.
    with service.lock:
        job = _job(service, batch_id)
        if not job:
            raise FileNotFoundError('找不到批次：' + str(batch_id))
        if summary_only:
            return _summary(service, job, offset, limit)
    folder, details, items = _build_batch_detail(service, job)
    manifest_path = None
    if details['ready_to_fill']:
        manifest = folder / 'results.json'
        with service.lock:
            if not manifest.is_file():
                folder.mkdir(parents=True, exist_ok=True)
                engine.write_json(manifest, details | {'results': items})
        manifest_path = str(manifest)
    return details | dict(results=items[offset:offset + limit], manifest_path=manifest_path,
                          manifest_requires_detail=False, offset=offset, limit=limit, total=len(items))


def write_results_manifest(service, batch_id, *, assume_render=None, assume_upload=None,
                           assume_workbook=_UNSET, assume_confirmed=None, assume_message=_UNSET):
    with service.lock:
        job = _job(service, batch_id)
        if not job:
            raise FileNotFoundError('找不到批次：' + str(batch_id))
    folder, details, items = _build_batch_detail(
        service, job,
        assume_render=assume_render,
        assume_upload=assume_upload,
        assume_workbook=assume_workbook,
        assume_confirmed=assume_confirmed,
        assume_message=assume_message,
    )
    if not details['ready_to_fill']:
        raise ValueError('批次尚未满足结单条件，无法写入 results.json')
    manifest = folder / 'results.json'
    with service.lock:
        folder.mkdir(parents=True, exist_ok=True)
        engine.write_json(manifest, details | {'results': items})
    return str(manifest)


def _start_pending(service, batch_id):
    with service.lock:
        job = _job(service, batch_id)
        reply = dict(ok=True, batch_id=batch_id, status=job['status'])
        if job['status'] != 'pending':
            return reply
        if service.queue.held:
            return reply | {'blocked_by': 'queue_held'}
        head = next(entry for entry in service.queue.jobs if entry['status'] == 'pending')
        if head['id'] != batch_id:
            return reply | {'blocked_by': 'fifo'}
        service.queue.command('start')
        return reply | {'status': _job(service, batch_id)['status']}


def refresh_results(service, batch_id):
    return write_results_manifest(service, batch_id)


def control_batch(service, batch_id, action):
    if action == 'resume':
        action = 'continue'
    if action not in ('start', 'pause', 'continue', 'retry', 'retry_failed', 'stop'):
        raise ValueError('不支持的批次操作')
    job = _job(service, batch_id)
    if not job:
        raise FileNotFoundError('找不到批次：' + str(batch_id))
    status = job['status']
    if action == 'retry_failed':
        if status == 'running':
            raise ValueError('本批正在运行中，无法重跑失败项')
        if status not in ('partial', 'failed', 'interrupted', 'stopped'):
            raise ValueError('本批没有可重跑的失败项')
        result = service.queue.command('retry_failed', batch_id)
        reply = dict(ok=True, batch_id=batch_id, status=result.get('status', 'running'))
        if result.get('task_id'):
            reply['task_id'] = result['task_id']
        return reply
    if status == 'running' and action in ('pause', 'continue', 'stop'):
        service.command('resume' if action == 'continue' else action, expected_queue_id=batch_id)
    elif status == 'pending' and action == 'pause':
        service.queue.command('pause_pending', batch_id)
    elif status == 'pending' and action in ('start', 'continue', 'retry'):
        return _start_pending(service, batch_id)
    elif status in ('partial', 'failed', 'interrupted', 'stopped') and action in ('continue', 'retry', 'start'):
        with service.lock:
            service.queue.command('retry', batch_id)
            return _start_pending(service, batch_id)
    elif status == 'done' and job.get('cloudId') and action in ('pause', 'continue', 'retry', 'start'):
        ident = job['cloudId']
        upload = service.cloud.jobs[ident]['upload']
        service.cloud.command(ident, 'pause' if action == 'pause' else 'start' if upload == 'waiting' else 'retry')
    elif status == 'done' and job.get('exportId'):
        ident = job['exportId']
        if action in ('pause', 'stop'):
            service.nas.control_upload(ident, action)
        else:
            service.nas.retry(ident)
    else:
        raise ValueError('本批当前状态不支持这个操作')
    return dict(ok=True, batch_id=batch_id)

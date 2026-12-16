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


def _trusted_batch_context(service, batch_id, plan, *, job=None, require_local_files=True):
    """Collect authoritative per-template output directories and stored run records for this batch."""
    if not require_local_files:
        return None, {}
    import batch_recovery
    try:
        output_root = Path(plan['output']).resolve()
    except (OSError, KeyError, TypeError):
        return None, {}
    cloud_id = (job or {}).get('cloudId') or plan.get('cloud', {}).get('exportId')
    with service.lock:
        entries = [
            entry for entry in service.history
            if (entry.get('queue_id') == batch_id
                or (cloud_id and entry.get('cloudId') == cloud_id))
        ]
    by_template = {}
    for entry in entries:
        template_ids = entry.get('template_ids') or []
        if len(template_ids) != 1:
            continue
        tid = template_ids[0]
        if tid in by_template:
            continue
        raw_path = entry.get('path')
        if not isinstance(raw_path, str) or not raw_path:
            continue
        try:
            directory = Path(raw_path).resolve()
        except (OSError, ValueError):
            continue
        if output_root not in directory.parents:
            continue
        records = None
        digests = None
        try:
            state = batch_recovery.stored_state(directory)
            if isinstance(state, dict):
                recs = state.get('records')
                identity = state.get('identity')
                ident_digests = identity.get('digests') if isinstance(identity, dict) else None
                if isinstance(recs, dict):
                    records = recs
                if isinstance(ident_digests, dict):
                    digests = ident_digests
        except (OSError, ValueError, TypeError, KeyError):
            records = None
            digests = None
        by_template[tid] = (directory, records, digests)
    return output_root, by_template


def _inspect_product(service, folder, product, product_rows, *, require_local_files=True,
                     verify_hash=True, missing_error=None, batch_id=None, template_id=None,
                     source_key=None, source_sha256=None, output_root=None, trusted_template=None):
    """Validate one product's ledger and deliverables, returning per-item states and summary counts."""
    import parallel_batch
    first = product['number']
    expected_len = len(product['files'])
    sku = product['folder']
    ledger_path = folder / 'products' / f'{first}.json'

    def all_errored(error_text, reason_text):
        entries = [dict(local_path=None, sha256=None, error=error_text) for _ in product_rows]
        has_err = bool(error_text)
        return dict(
            items=entries,
            rendered_count=0,
            rendered_set=0,
            failed_count=expected_len if has_err else 0,
            failed_set=1 if has_err else 0,
            reasons=[reason_text] if reason_text else [],
        )

    try:
        with service.lock:
            result = _read(ledger_path)
    except FileNotFoundError:
        reason = f'缺少产品账本 products/{first}.json（SKU {sku}）'
        return all_errored(missing_error, reason)
    except (OSError, ValueError, TypeError):
        reason = f'产品账本损坏 products/{first}.json（SKU {sku}）'
        return all_errored(reason, reason)

    if not isinstance(result, dict):
        reason = f'产品账本格式无效 products/{first}.json（SKU {sku}）'
        return all_errored(reason, reason)

    if batch_id is not None and 'batch_id' in result and result['batch_id'] != batch_id:
        reason = f'产品账本批次不匹配 products/{first}.json（SKU {sku}）'
        return all_errored(reason, reason)
    if template_id is not None and 'template_id' in result and result['template_id'] != template_id:
        reason = f'产品账本模板不匹配 products/{first}.json（SKU {sku}）'
        return all_errored(reason, reason)
    if source_key is not None and 'source' in result and result['source'] != source_key:
        reason = f'产品账本印花来源不匹配 products/{first}.json（SKU {sku}）'
        return all_errored(reason, reason)
    if source_sha256 is not None and 'source_sha256' in result and result['source_sha256'] != source_sha256:
        reason = f'产品账本印花校验值不匹配 products/{first}.json（SKU {sku}）'
        return all_errored(reason, reason)

    raw_error = result.get('error')
    if raw_error is not None and not isinstance(raw_error, str):
        reason = f'产品账本错误字段无效 products/{first}.json（SKU {sku}）'
        return all_errored(reason, reason)
    if raw_error:
        return all_errored(raw_error, f'产品渲染失败（SKU {sku}）：{raw_error}')

    files = result.get('files')
    if not isinstance(files, list) or len(files) != expected_len:
        reason = f'产品账本不完整 products/{first}.json（SKU {sku}）'
        return all_errored(reason, reason)

    expected_dir = None
    trusted_sha = None
    if require_local_files:
        expected_dir, trusted_records, trusted_digests = trusted_template or (None, None, None)
        if expected_dir is None or output_root is None or output_root not in expected_dir.parents:
            reason = f'产品账本缺少本批输出目录记录 products/{first}.json（SKU {sku}）'
            return all_errored(reason, reason)
        if (not isinstance(trusted_records, dict) or not isinstance(trusted_digests, dict)
                or (source_key is not None and source_sha256 is not None
                    and trusted_digests.get(source_key) != source_sha256)):
            reason = f'产品账本与本批源印花记录不符 products/{first}.json（SKU {sku}）'
            return all_errored(reason, reason)
        trusted_rec = trusted_records.get(source_key) if source_key is not None else None
        if (not isinstance(trusted_rec, dict) or trusted_rec.get('status') != '成功'
                or not isinstance(trusted_rec.get('sha256'), dict)):
            reason = f'产品账本与本批运行记录不符 products/{first}.json（SKU {sku}）'
            return all_errored(reason, reason)
        trusted_sha = {}
        for k, v in trusted_rec['sha256'].items():
            if isinstance(k, str) and '\x00' not in k:
                try:
                    trusted_sha[Path(k).as_posix()] = v
                except ValueError:
                    continue

    entries = []
    reasons = []
    seen_paths = set()
    rendered_count = 0
    failed_count = 0
    for row, entry in zip(product_rows, files):
        expected_rel = row['file']
        expected_parts = Path(expected_rel).parts
        item_error = None
        if not isinstance(entry, dict):
            item_error = f'产品账本条目无效 products/{first}.json（SKU {sku}）'
        elif not isinstance(entry.get('sha256'), str) or not entry['sha256']:
            item_error = f'产品账本缺少校验值 products/{first}.json（SKU {sku}）'
        elif 'slot' in entry and entry['slot'] != row['slot']:
            item_error = f'产品账本图位不匹配（期望 slot {row["slot"]}，实际 {entry["slot"]}）'
        elif 'scene_id' in entry and entry['scene_id'] != row['scene_id']:
            item_error = f'产品账本场景不匹配（期望 {row["scene_id"]}，实际 {entry["scene_id"]}）'
        elif 'relative_path' in entry and entry['relative_path'] != expected_rel:
            item_error = f'产品账本路径不匹配（期望 {expected_rel}，实际 {entry["relative_path"]}）'
        else:
            local_path = entry.get('local_path')
            if local_path is None:
                if require_local_files:
                    item_error = f'产品账本缺少本地路径 products/{first}.json（SKU {sku}）'
            elif not isinstance(local_path, str) or not local_path or '\x00' in local_path:
                item_error = f'产品账本本地路径无效 products/{first}.json（SKU {sku}）'
            else:
                target = Path(local_path)
                tail = target.parts[-len(expected_parts):]
                norm_key = str(target).casefold()
                if len(tail) != len(expected_parts) or tuple(p.casefold() for p in tail) != tuple(p.casefold() for p in expected_parts):
                    item_error = f'产品账本文件与目标图位不匹配（期望 {expected_rel}，实际 {target.name}）'
                elif norm_key in seen_paths:
                    item_error = f'产品账本存在重复文件路径：{target.name}'
                else:
                    seen_paths.add(norm_key)
                    try:
                        if require_local_files:
                            resolved = target.resolve()
                            expected_target = (expected_dir / expected_rel).resolve()
                            if (not target.is_absolute() or resolved != expected_target
                                    or output_root not in resolved.parents):
                                item_error = f'产品账本文件路径不属于本批输出目录：{target.name}（SKU {sku}）'
                            elif trusted_sha.get(expected_rel) != entry['sha256']:
                                item_error = f'产品账本校验值与本批运行记录不符：{target.name}（SKU {sku}）'
                        if not item_error:
                            if not target.is_file() or target.is_symlink():
                                item_error = f'已成功成品文件缺失：{target.name}（SKU {sku}）'
                            elif verify_hash and parallel_batch.sha256(target) != entry['sha256']:
                                item_error = f'已成功成品文件校验失败：{target.name}（SKU {sku}）'
                    except (OSError, ValueError):
                        item_error = f'已成功成品文件无法读取：{target.name}（SKU {sku}）'
        if item_error:
            entries.append(dict(local_path=None, sha256=None, error=item_error))
            reasons.append(item_error)
            failed_count += 1
        else:
            entries.append(dict(local_path=entry.get('local_path'), sha256=entry['sha256'], error=None))
            rendered_count += 1

    return dict(
        items=entries,
        rendered_count=rendered_count,
        rendered_set=1 if rendered_count == expected_len and failed_count == 0 else 0,
        failed_count=failed_count,
        failed_set=1 if failed_count > 0 else 0,
        reasons=reasons,
    )


def verify_completed_batch(service, plan, *, job=None, require_local_files=True, missing_error=None):
    explicit = plan['explicit']
    batch_id = explicit['batch_id']
    rows = explicit['rows']
    folder = _batch_directory(service, batch_id)
    output_root, by_template = _trusted_batch_context(
        service, batch_id, plan, job=job, require_local_files=require_local_files,
    )
    is_cloud = bool(job and job.get('cloudId') and explicit['mode'] == 'cloud')
    links = {}
    if is_cloud:
        _upload, links, _wb, _dest, _confirmed, _msg = _delivery(service, job, 'cloud', rows)
    rendered_count = rendered_sets = failed_count = failed_set_count = 0
    complete_count = complete_set_count = 0
    reasons = []
    for group_idx, group in enumerate(explicit['products']):
        template_id = plan['templates'][group_idx]['id']
        trusted_template = by_template.get(template_id)
        for source_key, product in group.items():
            first = product['number']
            expected_len = len(product['files'])
            sku = product['folder']
            product_rows = rows[first - 1:first - 1 + expected_len]
            info = _inspect_product(
                service, folder, product, product_rows,
                require_local_files=require_local_files,
                verify_hash=True,
                missing_error=missing_error or f'缺少产品账本 products/{first}.json（SKU {sku}）',
                batch_id=batch_id,
                template_id=template_id,
                source_key=source_key,
                source_sha256=explicit['digests'][source_key],
                output_root=output_root,
                trusted_template=trusted_template,
            )
            rendered_count += info['rendered_count']
            rendered_sets += info['rendered_set']
            failed_count += info['failed_count']
            failed_set_count += info['failed_set']
            reasons.extend(info['reasons'])
            if is_cloud:
                product_urls = 0
                for offset_in_product, checked in enumerate(info['items']):
                    receipt = links.get(first + offset_in_product)
                    if receipt and checked['sha256'] and receipt[0] == checked['sha256']:
                        product_urls += 1
                complete_count += product_urls
                if product_urls == expected_len:
                    complete_set_count += 1
    result = dict(
        ok=not reasons and rendered_count == len(rows),
        reasons=reasons,
        rendered_count=rendered_count,
        rendered_sets=rendered_sets,
        failed_count=failed_count,
        failed_set_count=failed_set_count,
    )
    if is_cloud:
        result.update(
            complete_count=complete_count,
            complete_set_count=complete_set_count,
            confirmed_count=complete_count,
        )
    return result


def init_retry_progress(service, plan):
    explicit = plan['explicit']
    batch_id = explicit['batch_id']
    rows = explicit['rows']
    folder = _batch_directory(service, batch_id)
    require_local = explicit['mode'] in ('local', 'cloud')
    output_root, by_template = _trusted_batch_context(
        service, batch_id, plan, require_local_files=require_local,
    )
    states = {}
    rendered_count = rendered_sets = failed_count = failed_set_count = 0
    for group_idx, group in enumerate(explicit['products']):
        template_id = plan['templates'][group_idx]['id']
        trusted_template = by_template.get(template_id)
        for source_key, product in group.items():
            first = product['number']
            size = len(product['files'])
            info = _inspect_product(
                service, folder, product, rows[first - 1:first - 1 + size],
                require_local_files=require_local,
                verify_hash=True,
                missing_error=None,
                batch_id=batch_id,
                template_id=template_id,
                source_key=source_key,
                source_sha256=explicit['digests'][source_key],
                output_root=output_root,
                trusted_template=trusted_template,
            )
            if info['rendered_set']:
                states[first] = ('ok', size)
                rendered_count += size
                rendered_sets += 1
            elif info['failed_count']:
                states[first] = ('fail', info['failed_count'], info['rendered_count'])
                rendered_count += info['rendered_count']
                failed_count += info['failed_count']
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
    template_id = plan['templates'][index]['id']
    rows = explicit['rows']
    folder = _batch_directory(service, explicit['batch_id']) / 'products'
    folder.mkdir(parents=True, exist_ok=True)

    def completed(key, record):
        root = directory()
        product = products[key]
        first = product['number']
        product_rows = rows[first - 1:first - 1 + len(product['files'])]
        result = dict(
            batch_id=explicit['batch_id'],
            template_id=template_id,
            source=key,
            source_sha256=explicit['digests'][key],
            error=record.get('error', ''),
            files=[],
        )
        for field in PASSTHROUGH_FIELDS:
            if field in product:
                result[field] = product[field]
        if record['status'] == '成功':
            result['files'] = [
                dict(
                    local_path=str(root / name) if not staged else None,
                    sha256=record['sha256'][name],
                    slot=row['slot'],
                    scene_id=row['scene_id'],
                    relative_path=row['file'],
                )
                for name, row in zip(record['outputs'], product_rows)
            ]
        with service.lock:
            # Windows readers cannot open a result during its atomic replacement.
            engine.write_json(folder / f'{first}.json', result)
            task_id = service.task['task_id']
            progress = service.task.get('contract_progress', {})
            if progress.get('task_id') != task_id:
                progress = dict(task_id=task_id, rendered_count=0, rendered_sets=0, failed_count=0, failed_set_count=0)
                service.task['contract_progress'] = progress
            if retry_states is not None:
                prev = retry_states.get(first)
                if prev is not None:
                    if prev[0] == 'ok':
                        progress['rendered_count'] -= prev[1]
                        progress['rendered_sets'] -= 1
                    elif prev[0] == 'fail':
                        progress['failed_count'] -= prev[1]
                        if len(prev) > 2:
                            progress['rendered_count'] -= prev[2]
                        progress['failed_set_count'] -= 1
                new_state = ('ok', len(result['files'])) if result['files'] else ('fail', len(product['files']), 0)
                retry_states[first] = new_state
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


def _delivery(service, job, mode, rows, *, require_formal_receipt=False):
    if mode == 'local':
        return None, {}, None, None, 0, ''
    if mode == 'cloud':
        ident = job['cloudId']
        with service.lock:
            status = dict(service.cloud.jobs.get(ident, {}))
        folder = service.cloud.root / ident
        upload = status.get('upload', 'waiting')
        links = {}
        urls_file = folder / 'urls.json'
        if urls_file.is_file():
            from cloud_export import receipt_links
            try:
                items, urls = receipt_links(
                    folder, {'exportId': ident, 'rows': rows}, service.cloud.api,
                    image_origins=getattr(service.cloud, 'image_origins', None),
                )
                links = {number: (items[number - 1]['sha256'], url) for number, url in urls.items()}
            except (ValueError, OSError, KeyError, TypeError) as exc:
                return 'failed', {}, None, None, 0, str(exc)
        elif require_formal_receipt:
            return 'failed', {}, None, None, 0, '云图回执 urls.json 缺失，无法结单'
        elif (folder / 'cloud.sqlite3').is_file():
            from cloud_export import checkpoint_links
            try:
                links = checkpoint_links(
                    folder, _read(folder / 'plan.json')['cloud'], service.cloud.api,
                    image_origins=getattr(service.cloud, 'image_origins', None),
                )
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
        cloud_manifest_failed = bool('cloudId' in job and cloud.get('upload') == 'failed' and cloud.get('deliveryStage') == 'manifest')
        use_verified = bool(live.get('verified') and (render in ('partial', 'failed') or cloud_manifest_failed))
        generated = live.get('rendered_count', 0) if use_verified else (image_count if render == 'done' else live.get('rendered_count', 0))
        done_sets = live.get('rendered_sets', 0) if use_verified else (set_count if render == 'done' else live.get('rendered_sets', 0))
        workbook = None
        upload = None
        message = ''
        confirmed = 0
        complete = generated
        if 'cloudId' in job:
            upload = cloud.get('upload', 'waiting')
            if use_verified:
                done_sets = live.get('complete_set_count', 0)
                complete = live.get('complete_count', 0)
                confirmed = live.get('confirmed_count', complete)
                message = cloud.get('message', '')
            else:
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
        failed_count = 0 if status == 'done' else live.get('failed_count', 0)
        failed_sets = 0 if status == 'done' else live.get('failed_set_count', 0)
        if render == 'failed' and not generated and not failed_count and job['message']:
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


def _build_batch_detail(service, job, *, render_override=None, assume_render=None, assume_upload=None,
                        assume_workbook=_UNSET, assume_confirmed=None, assume_message=_UNSET):
    batch_id = job['id']
    if assume_render is not None:
        render = assume_render
    elif render_override is not None:
        render = render_override
    else:
        with service.lock:
            task = service.task if service.task.get('queue_id') == batch_id else None
            render = _render_status(job, task)
    plan = _stored_plan(service, job['contract']['plan_id'])
    explicit = plan['explicit']
    rows = explicit['rows']
    folder = _batch_directory(service, batch_id)
    require_formal = bool(explicit['mode'] == 'cloud' and assume_upload == 'ready')
    upload, links, workbook, destination, confirmed, delivery_message = _delivery(
        service, job, explicit['mode'], rows, require_formal_receipt=require_formal,
    )
    if assume_upload is not None:
        upload = assume_upload
    if assume_workbook is not _UNSET:
        workbook = assume_workbook
    if assume_confirmed is not None:
        confirmed = assume_confirmed
    if require_formal and upload == 'ready' and workbook is not None:
        try:
            wb_path = Path(workbook)
            if not wb_path.is_file() or wb_path.is_symlink():
                upload = 'failed'
                workbook = None
                delivery_message = 'Excel 链接表文件缺失，请重新生成后结单'
        except (OSError, ValueError):
            upload = 'failed'
            workbook = None
            delivery_message = 'Excel 链接表路径无效，请重新生成后结单'
    cloud_stage = None
    if explicit['mode'] == 'cloud' and job.get('cloudId'):
        with service.lock:
            cloud_stage = service.cloud.jobs.get(job['cloudId'], {}).get('deliveryStage')
    items = []
    completed_sets = failed_sets = 0
    require_local = explicit['mode'] in ('local', 'cloud')
    output_root, by_template = _trusted_batch_context(
        service, batch_id, plan, job=job, require_local_files=require_local,
    )
    for group_idx, group in enumerate(explicit['products']):
        template_id = plan['templates'][group_idx]['id']
        trusted_template = by_template.get(template_id)
        for source_key, product in group.items():
            first = product['number']
            expected_len = len(product['files'])
            sku = product['folder']
            product_rows = rows[first - 1:first - 1 + expected_len]
            missing_err = None
            if job['status'] in ('partial', 'failed'):
                missing_err = job['message'] if job['status'] == 'failed' and job['message'] else f'缺少产品账本 products/{first}.json（SKU {sku}）'
            info = _inspect_product(
                service, folder, product, product_rows,
                require_local_files=require_local,
                verify_hash=True,
                missing_error=missing_err,
                batch_id=batch_id,
                template_id=template_id,
                source_key=source_key,
                source_sha256=explicit['digests'][source_key],
                output_root=output_root,
                trusted_template=trusted_template,
            )
            product_items = []
            for offset_in_product, (row, checked) in enumerate(zip(product_rows, info['items'])):
                receipt_key = first + offset_in_product if explicit['mode'] == 'cloud' else row['file']
                receipt = links.get(receipt_key)
                url = receipt[1] if receipt and receipt[0] == checked['sha256'] else None
                item = _base_row(row) | dict(local_path=checked['local_path'], sha256=checked['sha256'],
                                             url=url, error=checked['error'])
                if destination and checked['sha256']:
                    item['nas_path'] = str(destination / row['file'])
                product_items.append(item)
            items.extend(product_items)
            if all(item['url'] if upload is not None else item['sha256'] for item in product_items):
                completed_sets += 1
            if info['failed_set']:
                failed_sets += 1
    rendered = sum(bool(item['sha256']) for item in items)
    complete = sum(bool(item['url']) for item in items) if upload is not None else rendered
    failed = sum(bool(item['error']) for item in items)
    status = _status(render, upload)
    final_message = (job['message'] or delivery_message) if assume_message is _UNSET else assume_message
    manifest_failed = bool(upload == 'failed' and cloud_stage == 'manifest')
    confirmed_out = (complete if (render in ('partial', 'failed') or manifest_failed) else max(complete, confirmed)) if upload is not None else 0
    details = dict(schema_version=1, batch_id=batch_id, status=status, render=render, upload=upload,
                   set_count=sum(map(len, explicit['products'])), image_count=len(rows), rendered_count=rendered,
                   confirmed_count=confirmed_out, complete_count=complete,
                   complete_set_count=completed_sets, failed_count=failed, failed_set_count=failed_sets,
                   ready_to_fill=status == 'done' and complete == len(rows) and failed == 0,
                   message=final_message, workbook_path=workbook)
    return folder, details, items


def get_batch(service, batch_id, offset=0, limit=50, summary_only=False):
    if type(offset) is not int or type(limit) is not int or offset < 0 or not 1 <= limit <= 200:
        raise ValueError('offset 须为非负整数，limit 须为 1–200 的整数')
    if type(summary_only) is not bool:
        raise ValueError('summary_only 须为布尔值')
    # Capture job and live task render status atomically under one lock acquisition
    # so concurrent stop/completion transitions can never be spliced together.
    with service.lock:
        live_job = _job(service, batch_id)
        if not live_job:
            raise FileNotFoundError('找不到批次：' + str(batch_id))
        if summary_only:
            return _summary(service, live_job, offset, limit)
        job = copy.deepcopy(live_job)
        task = service.task if service.task.get('queue_id') == batch_id else None
        render = _render_status(job, task)
    folder, details, items = _build_batch_detail(service, job, render_override=render)
    manifest_path = None
    if details['ready_to_fill']:
        manifest = folder / 'results.json'
        with service.lock:
            current_job = _job(service, batch_id)
            current_task = service.task if service.task.get('queue_id') == batch_id else None
            current_render = _render_status(current_job, current_task) if current_job else None
            current_upload = (
                service.cloud.jobs.get(current_job['cloudId'], {}).get('upload')
                if current_job and current_job.get('cloudId') else None
            )
            still_ready = (
                current_job is not None
                and current_render == 'done'
                and (not current_job.get('cloudId') or current_upload == 'ready')
            )
            if still_ready:
                if not manifest.is_file():
                    folder.mkdir(parents=True, exist_ok=True)
                    engine.write_json(manifest, details | {'results': items})
                manifest_path = str(manifest)
            else:
                details['ready_to_fill'] = False
                if current_render is not None:
                    details['render'] = current_render
                    details['status'] = _status(current_render, current_upload if current_job and current_job.get('cloudId') else details['upload'])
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


def progress_snapshot(service, batch_id, *, assume_render=None, assume_upload=None, assume_message=_UNSET):
    with service.lock:
        job = _job(service, batch_id)
        if not job:
            return None
        prev_task_id = job.get('contract_progress', {}).get('task_id')
    _folder, details, _items = _build_batch_detail(
        service, job,
        assume_render=assume_render,
        assume_upload=assume_upload,
        assume_message=assume_message,
    )
    snapshot = dict(
        rendered_count=details['rendered_count'],
        rendered_sets=(details['set_count'] - details['failed_set_count'] if details['failed_set_count'] else (
            details['set_count'] if details['rendered_count'] == details['image_count'] else details['complete_set_count']
        )),
        failed_count=details['failed_count'],
        failed_set_count=details['failed_set_count'],
        complete_count=details['complete_count'],
        complete_set_count=details['complete_set_count'],
        confirmed_count=details['confirmed_count'],
        verified=True,
    )
    if prev_task_id is not None:
        snapshot['task_id'] = prev_task_id
    return snapshot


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

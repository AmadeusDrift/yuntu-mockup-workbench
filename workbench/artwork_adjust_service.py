"""Independent image studio (resize, crop, batch rename) preferences, previews, and resumable batches."""
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
import copy
import csv
import hashlib
import json
import math
import os
import threading
import time
import uuid
from pathlib import Path

from PIL import Image
import artwork_adjust
import batch_rename
import engine
from artwork_sources import discover, discover_cached, fast_resolved_str, fast_signature, signature, source_key
from export_naming import plan_outputs
from image_export import encode_image_bytes, export_pixels, save_image
from parallel_batch import append_record, batch_lock, replay_journal, sha256

DEFAULTS = {
    'input': '',
    'output': '',
    'preview_source': '',
    'limit': 0,
    'settings': copy.deepcopy(artwork_adjust.DEFAULT_SETTINGS),
}


def load_preferences(service):
    value = copy.deepcopy(DEFAULTS)
    saved = service._read('adjust-preferences.json', {})
    if isinstance(saved, dict):
        value.update({key: saved[key] for key in value if key in saved})
    value['settings'] = artwork_adjust.settings_checked(value['settings'])
    return value


def _output_directory(service, value, input_folder='', *, allow_nested=False):
    if not str(value).strip():
        raise ValueError('请选择输出文件夹')
    output = Path(value).resolve()
    if str(input_folder).strip():
        src = Path(input_folder).resolve()
        if output == src or output in src.parents:
            raise ValueError('输出文件夹必须与印花文件夹分开，不能与输入目录重叠')
        if src in output.parents and not allow_nested:
            raise ValueError('输出文件夹必须与印花文件夹分开，不能放在印花文件夹内部')
    for part in output.parts[1:]:
        if engine.safe_name(part) != part or part.endswith((' ', '.')):
            raise ValueError('输出文件夹名称无效：' + part)
    return output


def _limit(value):
    return artwork_adjust._number(value, '处理数量', 0, integer=True)


def _invalidate_scan_cache(service, *folders):
    scan_cache = getattr(service, 'scan_cache', None)
    if scan_cache is None:
        return
    for folder in folders:
        if folder:
            scan_cache.invalidate(folder)


def discover_adjust_images(input_folder, settings, *, exclude_dir=None, scan_cache=None):
    """Discover images using natural sort, optional recursion, junk-dir filter, and PNG preference."""
    src = Path(input_folder).resolve()
    paths = discover_cached(
        scan_cache,
        src,
        artwork_adjust.EXTENSIONS,
        exclude=[],
        recursive=bool(settings.get('input_recursive', True)),
        exclude_junk_dirs=bool(settings.get('exclude_junk_dirs', False)),
        prefer_png_over_jpg=bool(settings.get('prefer_png_over_jpg', False)),
    )
    if exclude_dir is not None:
        excl = Path(exclude_dir).resolve()
        excl_norm = os.path.normcase(str(excl))
        excl_prefix = excl_norm.rstrip('\\/') + os.sep
        filtered = []
        for p in paths:
            rp_norm = os.path.normcase(fast_resolved_str(p))
            if rp_norm == excl_norm or rp_norm.startswith(excl_prefix):
                continue
            filtered.append(p)
        paths = filtered
    return paths


def save_preferences(service, payload):
    if not isinstance(payload, dict):
        raise ValueError('印花调整设置无效')
    with service.lock:
        if service.task.get('kind') != 'adjust_preview':
            service.idle_required()
        previous = getattr(service, 'adjust_preferences', None) or load_preferences(service)
        values = copy.deepcopy(previous)
        for key in ('input', 'output', 'preview_source'):
            values[key] = str(payload.get(key, values.get(key, ''))).strip()
        values['settings'] = artwork_adjust.settings_checked(payload.get('settings', values['settings']))
        values['limit'] = _limit(payload.get('limit', values['limit']))
        service.save('adjust-preferences.json', values)
        service.adjust_preferences = values
    return {'ok': True}


def _source(service, value, settings=None):
    if not str(value).strip():
        raise ValueError('请选择一张印花图片或印花文件夹')
    source = Path(value).resolve()
    if source.is_dir():
        files = (discover_adjust_images(source, settings) if settings is not None
                 else service.input_images(source, []))
        if not files:
            raise ValueError('印花文件夹里没有支持的图片')
        source = files[0]
    if not source.is_file() or source.suffix.lower() not in artwork_adjust.EXTENSIONS:
        raise ValueError('请选择一张支持的印花图片')
    return source


def _collect_slots_from_ops(ops, found):
    for op in ops:
        if op.get('kind') == 'slot' and op.get('native_size'):
            found.append(tuple(int(v) for v in op['native_size'][:2]))
        if op.get('ops'):
            _collect_slots_from_ops(op['ops'], found)
        if op.get('base_op'):
            _collect_slots_from_ops([op['base_op']], found)


def template_slots(service):
    """Read smart-object slot dimensions from cached compiled templates (fallback to canvas)."""
    from cache import cache_key
    with service.lock:
        templates = copy.deepcopy(getattr(service, 'templates', []) or [])
    items = []
    for tpl in templates:
        tpl_id = tpl.get('id', '')
        tpl_name = tpl.get('name', tpl_id)
        seen_sizes = set()
        added = False
        try:
            manifest_path = service.cache.root / cache_key(tpl) / 'template.json'
            if manifest_path.is_file():
                cached = json.loads(manifest_path.read_bytes())
                for scene in cached.get('scenes', ()):
                    if scene.get('fixed'):
                        continue
                    slot_sizes = []
                    _collect_slots_from_ops(scene.get('ops', ()), slot_sizes)
                    for w, h in slot_sizes:
                        if w > 0 and h > 0 and (w, h) not in seen_sizes:
                            seen_sizes.add((w, h))
                            items.append({
                                'template_id': tpl_id,
                                'template_name': tpl_name,
                                'scene_name': scene.get('name', ''),
                                'width': w,
                                'height': h,
                                'source': 'slot',
                                'label': f'{tpl_name} · {scene.get("name", "槽位")} ({w}×{h})',
                            })
                            added = True
        except (OSError, ValueError, KeyError, TypeError):
            pass
        if not added:
            canvas = tpl.get('canvas')
            if isinstance(canvas, (list, tuple)) and len(canvas) == 2 and canvas[0] > 0 and canvas[1] > 0:
                w, h = int(canvas[0]), int(canvas[1])
                items.append({
                    'template_id': tpl_id,
                    'template_name': tpl_name,
                    'scene_name': '画布',
                    'width': w,
                    'height': h,
                    'source': 'canvas',
                    'label': f'{tpl_name} · 画布 ({w}×{h})',
                })
    return {'slots': items}


def _estimate_output_specs(paths, settings):
    """Predict exact per-file output dimensions, split counts, and concrete extensions before planning."""
    is_lossless = artwork_adjust.is_lossless_rename_only(settings)
    need_dims = (
        settings.get('enable_rename')
        and settings.get('rename', {}).get('mode') == 'template'
        and ('{width' in settings['rename'].get('template', '') or '{height' in settings['rename'].get('template', ''))
    )
    need_splits = settings.get('enable_crop') and settings.get('crop_mode') in ('squares', 'triptych')
    need_keep_fmt = (not is_lossless) and (
        not settings.get('enable_resize', True) or settings.get('format') == 'keep'
    )
    dims = {}
    splits = {}
    formats = {}
    if is_lossless and not need_dims:
        return dims, splits, formats
    if not (need_dims or need_splits or need_keep_fmt):
        return dims, splits, formats
    for path in paths:
        rp = str(Path(path).resolve())
        try:
            spec = artwork_adjust.predict_output_spec(path, settings)
            if need_dims:
                dims[rp] = spec['output_size']
            if need_splits:
                splits[rp] = spec['split_count']
            if need_keep_fmt or is_lossless:
                formats[rp] = spec['ext']
        except (OSError, ValueError):
            if need_dims:
                dims[rp] = (0, 0)
            if need_splits:
                splits[rp] = 3 if settings.get('crop_mode') == 'triptych' else 1
    return dims, splits, formats


def rename_preview(service, payload):
    """Dry-run batch rename and return paginated old -> new filename mapping with conflict flags."""
    if not isinstance(payload, dict):
        raise ValueError('改名预览参数无效')
    settings = artwork_adjust.settings_checked(payload.get('settings', {}))
    limit = _limit(payload.get('limit', 0))
    query = str(payload.get('query', '') or '').strip().casefold()
    offset = max(0, int(payload.get('offset', 0) or 0))
    page_size = max(1, min(200, int(payload.get('page_size', 50) or 50)))

    input_folder = str(payload.get('input', '') or '').strip()
    single_source = str(payload.get('source', '') or '').strip()
    output_folder = str(payload.get('output', '') or '').strip()

    if input_folder:
        src_root = Path(input_folder).resolve()
        if not src_root.is_dir():
            raise ValueError('请选择存在的印花文件夹')
        excl = None
        if output_folder and settings.get('allow_nested_output'):
            cand_out = Path(output_folder).resolve()
            if src_root in cand_out.parents:
                excl = cand_out
        paths = discover_adjust_images(src_root, settings, exclude_dir=excl)
        if limit:
            paths = paths[:limit]
    elif single_source:
        src_file = _source(service, single_source, settings)
        src_root = src_file.parent
        paths = [src_file]
    else:
        return {
            'total_inputs': 0,
            'total_outputs': 0,
            'matched': 0,
            'conflict_count': 0,
            'dedupe_count': 0,
            'warning_count': 0,
            'is_lossless_copy': artwork_adjust.is_lossless_rename_only(settings),
            'offset': 0,
            'page_size': page_size,
            'items': [],
        }

    dims, splits, formats = _estimate_output_specs(paths, settings)
    plan = batch_rename.plan_batch_rename(
        paths, src_root, settings,
        dimensions_map=dims, split_counts=splits, formats_map=formats, strict_raise=False,
    )
    items = plan['items']
    if query:
        items = [
            it for it in items
            if query in it['rel_path'].casefold()
            or query in it['original_name'].casefold()
            or query in it['new_name'].casefold()
            or any(query in out.casefold() for out in it['outputs'])
        ]
    matched = len(items)
    offset = min(offset, max(0, (matched - 1) // page_size) * page_size) if matched else 0
    return {
        'total_inputs': plan['total_inputs'],
        'total_outputs': plan['total_outputs'],
        'matched': matched,
        'conflict_count': plan['conflict_count'],
        'dedupe_count': plan['dedupe_count'],
        'warning_count': plan['warning_count'],
        'is_lossless_copy': plan['is_lossless_copy'],
        'conflicts': plan['conflicts'],
        'offset': offset,
        'page_size': page_size,
        'items': items[offset:offset + page_size],
    }


def preview(service, source, settings):
    settings = artwork_adjust.settings_checked(settings)
    source = _source(service, source, settings)

    def work():
        stamp = signature(source)
        folder = service.root / 'artworks' / 'adjust'
        folder.mkdir(parents=True, exist_ok=True)
        token = uuid.uuid4().hex
        original_path = folder / (token + '_original.png')
        processed_path = folder / (token + '.png')
        stage_path = folder / (token + '_stage.png')
        split_paths = []
        crop_stage_url = ''
        crop_stage_size = None
        with artwork_adjust.load_source(source) as original:
            if settings['crop_mode'] in ('triptych', 'squares') or settings.get('crop_overrides'):
                outputs, info = artwork_adjust.process_image_outputs(original, settings, source_key=str(source))
            else:
                single_out, info = artwork_adjust.process_image(original, settings)
                outputs = [single_out]
            try:
                if service.control.stop.is_set():
                    return
                first = outputs[0]
                eff_fmt, fmt_fallback = artwork_adjust.resolve_output_format(
                    settings, source, image=first, produced_alpha=info.get('produced_alpha', False)
                )
                # Compute estimated file size & effective quality if lossy or size-limited
                estimated_bytes = None
                effective_quality = settings['quality']
                size_limit_exceeded = False
                if artwork_adjust.is_lossless_rename_only(settings):
                    estimated_bytes = source.stat().st_size
                elif settings['max_file_size_kb'] > 0 or eff_fmt in ('jpg', 'webp'):
                    data, effective_quality, size_limit_exceeded = encode_image_bytes(
                        first, eff_fmt,
                        quality=settings['quality'],
                        ppi=settings['ppi'],
                        max_file_size_kb=settings['max_file_size_kb'],
                    )
                    estimated_bytes = len(data)
                with export_pixels(first, eff_fmt) as thumbnail:
                    thumbnail.thumbnail((1600, 1600), Image.Resampling.LANCZOS)
                    thumbnail.save(processed_path, format='PNG')
                split_urls = ['/media/artworks/adjust/' + processed_path.name]
                for idx, extra in enumerate(outputs[1:], 2):
                    if service.control.stop.is_set():
                        return
                    sp = folder / f'{token}_part{idx:02d}.png'
                    with export_pixels(extra, eff_fmt) as thumb_part:
                        thumb_part.thumbnail((1200, 1200), Image.Resampling.LANCZOS)
                        thumb_part.save(sp, format='PNG')
                    split_paths.append(sp)
                    split_urls.append('/media/artworks/adjust/' + sp.name)
            finally:
                for img in outputs:
                    img.close()
            if settings['enable_crop'] and (
                settings['crop_mode'] in ('rect', 'circle')
                or settings['rotate'] or settings['flip_h'] or settings['flip_v']
            ):
                stage_img, _ = artwork_adjust.build_crop_stage_image(original, settings)
                try:
                    crop_stage_size = list(stage_img.size)
                    stage_img.thumbnail((1600, 1600), Image.Resampling.LANCZOS)
                    stage_img.save(stage_path, format='PNG')
                    crop_stage_url = '/media/artworks/adjust/' + stage_path.name
                finally:
                    stage_img.close()
            original.thumbnail((1600, 1600), Image.Resampling.LANCZOS)
            original.save(original_path, format='PNG')
        if signature(source) != stamp:
            for p in (original_path, processed_path, stage_path, *split_paths):
                p.unlink(missing_ok=True)
            raise ValueError('印花在生成预览时发生变化，请重新生成')
        if service.control.stop.is_set():
            return
        result = dict(
            info,
            source=str(source),
            settings=copy.deepcopy(settings),
            url='/media/artworks/adjust/' + processed_path.name,
            original_url='/media/artworks/adjust/' + original_path.name,
            crop_stage_url=crop_stage_url or ('/media/artworks/adjust/' + original_path.name),
            crop_stage_size=crop_stage_size or info.get('crop_stage_size') or info.get('source_size'),
            split_urls=split_urls,
            effective_format=eff_fmt,
            format_fallback=fmt_fallback,
            estimated_bytes=estimated_bytes,
            effective_quality=effective_quality,
            size_limit_exceeded=size_limit_exceeded,
            is_lossless_copy=artwork_adjust.is_lossless_rename_only(settings),
        )
        service.update(adjust_preview=result, progress=1, total=1)
        cached = sorted(folder.glob('*.png'), key=lambda path: path.stat().st_mtime, reverse=True)
        for old in cached[48:]:
            if not old.is_symlink() and old.resolve().parent == folder.resolve():
                old.unlink(missing_ok=True)

    return service.start('adjust_preview', work)


def _remember(service, values):
    with service.lock:
        preferences = copy.deepcopy(getattr(service, 'adjust_preferences', None) or load_preferences(service))
        preferences.update(values)
        service.save('adjust-preferences.json', preferences)
        service.adjust_preferences = preferences


def _use_legacy_batch_engine(settings):
    """Preserve bit-for-bit backward compatibility for legacy adjust_batch callers and tests."""
    return (
        settings.get('output_layout', 'legacy_folder') == 'legacy_folder'
        and not settings.get('enable_rename', False)
        and settings.get('enable_crop', True)
        and settings.get('enable_resize', True)
        and settings.get('crop_mode', 'none') not in ('triptych', 'squares')
        and settings.get('format', 'png') in ('png', 'jpg')
        and int(settings.get('max_file_size_kb', 0) or 0) == 0
        and not artwork_adjust.is_lossless_rename_only(settings)
        and bool(settings.get('input_recursive', True))
        and not bool(settings.get('exclude_junk_dirs', False))
        and not bool(settings.get('prefer_png_over_jpg', False))
        and not bool(settings.get('allow_nested_output', False))
        and int(settings.get('workers', 0) or 0) == 0
    )


def _write_bytes_atomic(target, data):
    target = Path(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f'.{target.name}.{uuid.uuid4().hex[:8]}.part')
    try:
        with open(tmp, 'wb') as out:
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
        os.replace(tmp, target)
        return len(data), hashlib.sha256(data).hexdigest()
    except BaseException:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _studio_meta_dir(service_root, dest):
    """Store image-studio batch checkpoints outside the user output directory so mockup discovery sees every image."""
    batch_id = hashlib.sha256(os.path.normcase(str(Path(dest).resolve())).encode('utf-8')).hexdigest()[:16]
    return Path(service_root) / 'adjust-batches' / batch_id


def _studio_checkpoint(meta_dir, state, files_meta, source_root, journal=None):
    meta_dir = Path(meta_dir)
    meta_dir.mkdir(parents=True, exist_ok=True)
    path = meta_dir / '运行状态.json'
    tmp = path.with_name(path.name + '.part')
    with open(tmp, 'w', encoding='utf-8') as stream:
        json.dump(state, stream, ensure_ascii=False, indent=2)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(tmp, path)
    csv_path = meta_dir / '处理记录.csv'
    csv_tmp = csv_path.with_name(csv_path.name + '.part')
    with open(csv_tmp, 'w', encoding='utf-8-sig', newline='') as stream:
        writer = csv.writer(stream)
        writer.writerow(['输入文件', '结果', '输出张数', '输出文件', '说明'])
        for rel_key, _, _ in files_meta:
            row = state['records'].get(rel_key)
            if row:
                writer.writerow([
                    rel_key, row.get('status', ''), row.get('count', 0),
                    '; '.join(row.get('outputs', ())), row.get('error', '') or row.get('warning', ''),
                ])
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(csv_tmp, csv_path)
    if journal is not None:
        journal.seek(0)
        journal.truncate()
        journal.flush()
        os.fsync(journal.fileno())


def _studio_record_intact(dest, record):
    if record.get('status') != '成功' or not record.get('outputs'):
        return False
    for rel in record['outputs']:
        p = dest / rel
        if Path(rel).is_absolute() or not p.is_file():
            return False
        exp_size = record.get('sizes', {}).get(rel)
        if exp_size is not None and p.stat().st_size != exp_size:
            return False
        exp_hash = record.get('sha256', {}).get(rel)
        if exp_hash and sha256(p) != exp_hash:
            return False
    return True


def _run_studio_batch(service_root, source, output, settings, files_with_sig, plan, *,
                      resume=None, resume_meta_dir=None, control=None, progress=lambda *args: None):
    """High-concurrency image studio batch engine supporting flat/preserve_tree, lossless rename copy, splits, and resume."""
    start = time.perf_counter()
    control = control or engine.Control()
    is_lossless = artwork_adjust.is_lossless_rename_only(settings)
    conflict_policy = (settings.get('rename') or {}).get('conflict_policy', 'dedupe') if settings.get('enable_rename') else 'dedupe'
    cores = max(1, os.cpu_count() or 4)
    if int(settings.get('workers', 0) or 0) > 0:
        workers = int(settings['workers'])
    elif is_lossless:
        workers = min(8, max(4, cores))
    else:
        workers = min(8, max(4, (cores + 1) // 2))

    files_meta = [(source_key(p, source), size, mtime) for p, size, mtime in files_with_sig]
    plan_by_rel = {item['rel_path']: item for item in plan['items']}
    identity = {
        'schema': 'image_studio_v1',
        'input': str(source),
        'settings': settings,
        'files': [[rel, size, mtime] for rel, size, mtime in files_meta],
    }

    dest = Path(resume) if resume else engine.unique_dir(output, '图片处理')
    dest.mkdir(parents=True, exist_ok=True)
    if resume_meta_dir is not None:
        meta_dir = Path(resume_meta_dir)
    elif resume and (Path(resume) / '运行状态.json').is_file():
        meta_dir = Path(resume)
    else:
        meta_dir = _studio_meta_dir(service_root, dest)
    meta_dir.mkdir(parents=True, exist_ok=True)

    with batch_lock(meta_dir):
        if resume:
            state = json.loads((meta_dir / '运行状态.json').read_text(encoding='utf-8'))
            replay_journal(meta_dir, state)
            if state.get('identity') != identity:
                raise ValueError('输入文件或处理设置与原批次不同，不能继续该批次')
        else:
            state = {'identity': identity, 'records': {}, 'schema': 'image_studio_v1', 'dest': str(dest)}

        # Runtime collision ownership map (folded_rel -> owner_rel_key) prevents any silent overwrite.
        alloc_lock = threading.Lock()
        owner_by_output = {}
        for owner_rel, rec in state['records'].items():
            for out_rel in rec.get('outputs', ()):
                owner_by_output[out_rel.casefold()] = owner_rel
        for item in plan['items']:
            for out_rel in item['outputs']:
                owner_by_output.setdefault(out_rel.casefold(), item['rel_path'])

        def claim_output_rel(candidate_rel, owner_rel):
            with alloc_lock:
                folded = candidate_rel.casefold()
                existing_owner = owner_by_output.get(folded)
                if existing_owner is None or existing_owner == owner_rel:
                    owner_by_output[folded] = owner_rel
                    return candidate_rel, False
                if conflict_policy == 'error':
                    raise ValueError(f'目标文件名冲突，已拦截以防覆盖：{candidate_rel}（已由 {existing_owner} 占用）')
                p = Path(candidate_rel)
                parent_str = '' if str(p.parent) in ('', '.') else p.parent.as_posix()
                base_stem = p.stem
                ext = p.suffix
                counter = 2
                while True:
                    cand_stem = batch_rename._dedupe_stem(base_stem, counter, ext_len=len(ext))
                    cand_fname = cand_stem + ext
                    cand_rel = f'{parent_str}/{cand_fname}' if parent_str else cand_fname
                    if cand_rel.casefold() not in owner_by_output:
                        owner_by_output[cand_rel.casefold()] = owner_rel
                        return cand_rel, True
                    counter += 1

        state['status'] = '运行中'
        state['mode'] = 'lossless_copy' if is_lossless else 'image_process'
        state['dest'] = str(dest)
        _studio_checkpoint(meta_dir, state, files_meta, source)
        progress(0, len(files_with_sig), '', '运行中', str(dest))

        completed = 0
        next_idx = 0
        failed_exc = False

        def process_one(src_path, rel_key, expected_sig):
            if signature(src_path) != tuple(expected_sig):
                raise ValueError('原图在批次准备后发生变化，请新建批次')
            planned = plan_by_rel[rel_key]
            target_rels = planned['outputs']
            sizes = {}
            hashes = {}
            warnings = list(planned.get('warnings', ()))
            if is_lossless:
                rel_out, renamed_dyn = claim_output_rel(target_rels[0], rel_key)
                if renamed_dyn:
                    warnings.append(f'防覆盖自动调整为 {Path(rel_out).name}')
                dst_path = dest / rel_out
                sz, dg = batch_rename.copy_file_atomic(src_path, dst_path)
                sizes[rel_out] = sz
                hashes[rel_out] = dg
                return {
                    'status': '成功',
                    'count': 1,
                    'outputs': [rel_out],
                    'sizes': sizes,
                    'sha256': hashes,
                    'lossless_copy': True,
                    'warning': '；'.join(warnings) if warnings else '',
                }
            images, info = artwork_adjust.process_file_outputs(src_path, settings)
            try:
                eff_fmt, fmt_fallback = artwork_adjust.resolve_output_format(
                    settings, src_path, image=images[0], produced_alpha=info.get('produced_alpha', False)
                )
                if fmt_fallback:
                    warnings.append('含透明区域，已自动保存为 PNG')
                actual_outputs = []
                if len(images) == len(target_rels):
                    out_rels = target_rels
                else:
                    base_p = Path(target_rels[0])
                    base_stem = base_p.stem
                    ext = '.' + eff_fmt
                    parent_str = '' if str(base_p.parent) in ('', '.') else base_p.parent.as_posix()
                    pad_w = max(2, len(str(len(images))))
                    out_rels = []
                    for idx_p in range(1, len(images) + 1):
                        fname = f'{base_stem}-{idx_p:0{pad_w}d}{ext}' if len(images) > 1 else f'{base_stem}{ext}'
                        out_rels.append(f'{parent_str}/{fname}' if parent_str else fname)
                for img, rel_out in zip(images, out_rels):
                    out_p = Path(rel_out)
                    desired_ext = '.' + eff_fmt
                    if out_p.suffix.lower() != desired_ext and not (desired_ext == '.jpg' and out_p.suffix.lower() == '.jpeg'):
                        rel_out = out_p.with_suffix(desired_ext).as_posix()
                    rel_out, renamed_dyn = claim_output_rel(rel_out, rel_key)
                    if renamed_dyn:
                        warnings.append(f'防覆盖自动调整为 {Path(rel_out).name}')
                    data, eff_q, exceeded = encode_image_bytes(
                        img, eff_fmt,
                        quality=settings['quality'],
                        ppi=settings['ppi'],
                        max_file_size_kb=settings['max_file_size_kb'],
                    )
                    if exceeded:
                        warnings.append(f'{Path(rel_out).name} 在最低质量下仍超过 {settings["max_file_size_kb"]} KB 上限')
                    sz, dg = _write_bytes_atomic(dest / rel_out, data)
                    sizes[rel_out] = sz
                    hashes[rel_out] = dg
                    actual_outputs.append(rel_out)
                return {
                    'status': '成功',
                    'count': len(actual_outputs),
                    'outputs': actual_outputs,
                    'sizes': sizes,
                    'sha256': hashes,
                    'format': eff_fmt,
                    'warning': '；'.join(dict.fromkeys(warnings)) if warnings else '',
                }
            finally:
                for img in images:
                    img.close()

        journal_path = meta_dir / '批次进度追加.jsonl'
        try:
            with open(journal_path, 'a+', encoding='utf-8', newline='\n') as journal, \
                 ThreadPoolExecutor(max_workers=workers, thread_name_prefix='img-studio') as pool:
                pending = {}
                while next_idx < len(files_with_sig) or pending:
                    while (next_idx < len(files_with_sig)
                           and len(pending) < workers
                           and not control.stop.is_set()
                           and not control.paused.is_set()):
                        src_path, sz, mtime = files_with_sig[next_idx]
                        rel_key = files_meta[next_idx][0]
                        next_idx += 1
                        prev_rec = state['records'].get(rel_key, {})
                        if _studio_record_intact(dest, prev_rec):
                            completed += 1
                            progress(completed, len(files_with_sig), rel_key, '已完成，跳过', str(dest))
                            continue
                        fut = pool.submit(process_one, src_path, rel_key, (sz, mtime))
                        pending[fut] = rel_key

                    if not pending:
                        if control.stop.is_set():
                            break
                        if next_idx >= len(files_with_sig):
                            break
                        control.stop.wait(0.08)
                        continue

                    done_set, _ = wait(pending, timeout=0.08, return_when=FIRST_COMPLETED)
                    for fut in done_set:
                        rel_key = pending.pop(fut)
                        try:
                            record = fut.result()
                        except Exception as exc:
                            record = {'status': '失败', 'count': 0, 'outputs': [], 'error': str(exc)}
                        append_record(journal, rel_key, record)
                        state['records'][rel_key] = record
                        completed += 1
                        progress(completed, len(files_with_sig), rel_key, record['status'], str(dest))
        except BaseException:
            failed_exc = True
            raise
        finally:
            state['status'] = '处理中断' if failed_exc else ('已停止' if control.stop.is_set() else '已完成')
            state['last_run_seconds'] = round(time.perf_counter() - start, 3)
            with open(journal_path, 'a+', encoding='utf-8', newline='\n') as journal:
                _studio_checkpoint(meta_dir, state, files_meta, source, journal=journal)
    return dest, state, meta_dir


def batch(service, input_folder, output_folder, settings, limit=0, resume=None, *, resume_meta_dir=None):
    settings = artwork_adjust.settings_checked(settings)
    limit = _limit(limit)
    source = Path(input_folder).resolve()
    if not str(input_folder).strip() or not source.is_dir():
        raise ValueError('请选择存在的印花文件夹')
    output = _output_directory(
        service, output_folder, source,
        allow_nested=bool(settings.get('allow_nested_output', False)),
    )
    excl = output if (settings.get('allow_nested_output') and source in output.parents) else None
    images = discover_adjust_images(
        source, settings, exclude_dir=excl,
        scan_cache=None if resume else getattr(service, 'scan_cache', None),
    )
    if not images:
        raise ValueError('印花文件夹里没有支持的图片')
    selected = images[:limit] if limit else images
    files = [(path, *fast_signature(path)) for path in selected]

    resume_state_file = None
    if resume_meta_dir is not None and (Path(resume_meta_dir) / '运行状态.json').is_file():
        resume_state_file = Path(resume_meta_dir) / '运行状态.json'
    elif resume is not None and (Path(resume) / '运行状态.json').is_file():
        resume_state_file = Path(resume) / '运行状态.json'

    # Only resume pre-existing legacy parallel_batch directories whose 运行状态.json lives in dest.
    use_legacy = (
        resume_state_file is not None
        and json.loads(resume_state_file.read_text(encoding='utf-8')).get('schema') != 'image_studio_v1'
    )
    if use_legacy:
        plan_outputs(files, 1, settings, engine.safe_name, source_root=source)
        rename_plan = None
    elif _use_legacy_batch_engine(settings):
        legacy_plans = plan_outputs(files, 1, settings, engine.safe_name, source_root=source)
        rename_plan = {
            'items': [
                {
                    'rel_path': rel_key,
                    'outputs': [f"{entry['folder']}/{fname}" for fname in entry['files']],
                    'warnings': [],
                }
                for rel_key, entry in legacy_plans.items()
            ]
        }
    else:
        dims, splits, formats = _estimate_output_specs(selected, settings)
        rename_plan = batch_rename.plan_batch_rename(
            files, source, settings,
            dimensions_map=dims, split_counts=splits, formats_map=formats, strict_raise=True,
        )
    with service.lock:
        service.idle_required()

    def work():
        service.close()
        if service.control.stop.is_set():
            return
        _remember(service, dict(input=str(source), output=str(output), settings=settings, limit=limit))
        created_at = time.strftime('%Y-%m-%d %H:%M:%S')
        batch_title = '印花调整' if use_legacy else '图片处理'

        def remember_history(dest, status, records, meta_dir=None):
            entry = dict(
                path=str(dest), name=batch_title, kind='adjust_batch', template_ids=[],
                template_names=[], status=status, created_at=created_at, settings=settings,
                input=str(source), output=str(output), counts={
                    'success': sum(record['status'] == '成功' for record in records.values()),
                    'failed': sum(record['status'] == '失败' for record in records.values()),
                },
            )
            if meta_dir is not None:
                entry['meta_dir'] = str(meta_dir)
            with service.lock:
                previous = next((item for item in service.history if item['path'] == str(dest)), None)
                if previous:
                    entry['created_at'] = previous.get('created_at', created_at)
                    if meta_dir is None and previous.get('meta_dir'):
                        entry['meta_dir'] = previous['meta_dir']
                service.history = [entry] + [item for item in service.history if item['path'] != str(dest)]
                service.save('history.json', service.history)

        def progress(n, total, name, status, dest):
            if n == 0 and not name:
                remember_history(dest, '运行中', {}, meta_dir=(None if use_legacy else _studio_meta_dir(service.root, dest)))
                service.update(results=[str(dest)])
            service.update(progress=n, total=total, message=f'{batch_title} · {name} · {status}')

        if use_legacy:
            manifest = artwork_adjust.ensure_manifest(service.root)
            dest, state = artwork_adjust.batch(
                manifest, source, output, settings, limit=limit,
                resume=resume, control=service.control, progress=progress,
            )
            meta_dir = None
        else:
            dest, state, meta_dir = _run_studio_batch(
                service.root, source, output, settings, files, rename_plan,
                resume=resume, resume_meta_dir=resume_meta_dir, control=service.control, progress=progress,
            )
        remember_history(dest, state['status'], state['records'], meta_dir=meta_dir)
        _invalidate_scan_cache(service, output, dest)
        service.update(results=[str(dest)])

    return service.start('adjust_batch', work)


def resume(service, path):
    entry = next((item for item in service.history if item['path'] == str(path)
                  and item.get('kind') == 'adjust_batch'), None)
    if not entry:
        raise ValueError('这个印花调整批次不在本机记录中')
    meta_dir = entry.get('meta_dir')
    state_file = (Path(meta_dir) / '运行状态.json') if meta_dir else (Path(path) / '运行状态.json')
    if not state_file.is_file() and (Path(path) / '运行状态.json').is_file():
        state_file = Path(path) / '运行状态.json'
        meta_dir = None
    state = json.loads(state_file.read_text(encoding='utf-8'))
    identity = state['identity']
    return batch(service, identity['input'], entry['output'], identity['settings'],
                 limit=len(identity['files']), resume=path, resume_meta_dir=meta_dir)


def export_single(service, source, output_folder, settings):
    settings = artwork_adjust.settings_checked(settings)
    source = _source(service, source, settings)
    output = _output_directory(service, output_folder)
    is_lossless = artwork_adjust.is_lossless_rename_only(settings)
    use_legacy_name = (
        settings.get('output_layout', 'legacy_folder') == 'legacy_folder'
        and not settings.get('enable_rename', False)
        and settings.get('crop_mode', 'none') not in ('triptych', 'squares')
        and settings.get('format', 'png') in ('png', 'jpg')
        and not is_lossless
    )
    if use_legacy_name:
        files = [(source, *signature(source))]
        planned = plan_outputs(files, 1, settings, engine.safe_name, source_root=source.parent)
        planned_names = [planned[source.name]['files'][0]]
    else:
        dims, splits, formats = _estimate_output_specs([source], settings)
        plan = batch_rename.plan_batch_rename(
            [source], source.parent, settings,
            dimensions_map=dims, split_counts=splits, formats_map=formats, strict_raise=True,
        )
        planned_names = [Path(rel).name for rel in plan['items'][0]['outputs']]

    def work():
        service.close()
        stamp = signature(source)
        prefix = '印花调整' if use_legacy_name else '图片处理'
        if is_lossless:
            if signature(source) != stamp:
                raise ValueError('印花在处理时发生变化，请重新导出')
            if service.control.stop.is_set():
                return
            destination = engine.unique_dir(output, prefix)
            path = destination / planned_names[0]
            sz, _ = batch_rename.copy_file_atomic(source, path)
            with Image.open(source) as hdr:
                w, h = hdr.size
            info = {'source_size': [w, h], 'output_size': [w, h], 'width': w, 'height': h,
                    'ppi': settings['ppi'], 'lossless_copy': True, 'bytes': sz, 'outputs': [str(path)]}
            _remember(service, dict(preview_source=str(source), output=str(output), settings=settings))
            _invalidate_scan_cache(service, output, destination)
            service.update(results=[str(destination)], progress=1, total=1,
                           adjust_export=dict(info, source=str(source), path=str(path), settings=settings))
            return

        outputs, info = artwork_adjust.process_file_outputs(source, settings)
        try:
            if signature(source) != stamp:
                raise ValueError('印花在处理时发生变化，请重新导出')
            if service.control.stop.is_set():
                return
            eff_fmt, fmt_fallback = artwork_adjust.resolve_output_format(
                settings, source, image=outputs[0], produced_alpha=info.get('produced_alpha', False)
            )
            destination = engine.unique_dir(output, prefix)
            written_paths = []
            warnings = []
            if fmt_fallback:
                warnings.append('含透明区域，已自动保存为 PNG')
            if len(outputs) == len(planned_names):
                names = planned_names
            else:
                stem = Path(planned_names[0]).stem
                pad_w = max(2, len(str(len(outputs))))
                names = [f'{stem}-{i:0{pad_w}d}.{eff_fmt}' if len(outputs) > 1 else f'{stem}.{eff_fmt}'
                         for i in range(1, len(outputs) + 1)]
            for img, name in zip(outputs, names):
                p_name = Path(name)
                if p_name.suffix.lower() != '.' + eff_fmt and not (eff_fmt == 'jpg' and p_name.suffix.lower() == '.jpeg'):
                    name = p_name.with_suffix('.' + eff_fmt).name
                target = destination / name
                if settings['max_file_size_kb'] > 0 or eff_fmt == 'webp':
                    data, _, exceeded = encode_image_bytes(
                        img, eff_fmt,
                        quality=settings['quality'],
                        ppi=settings['ppi'],
                        max_file_size_kb=settings['max_file_size_kb'],
                    )
                    if exceeded:
                        warnings.append(f'{name} 在最低质量下仍超过 {settings["max_file_size_kb"]} KB 上限')
                    _write_bytes_atomic(target, data)
                else:
                    save_image(img, target, dict(settings, format=eff_fmt))
                written_paths.append(str(target))
        finally:
            for img in outputs:
                img.close()
        _remember(service, dict(preview_source=str(source), output=str(output), settings=settings))
        _invalidate_scan_cache(service, output, destination)
        service.update(
            results=[str(destination)], progress=1, total=1,
            adjust_export=dict(
                info, source=str(source), path=written_paths[0], outputs=written_paths,
                effective_format=eff_fmt, format_fallback=fmt_fallback,
                warnings=warnings, settings=settings,
            ),
        )

    return service.start('adjust_export', work)

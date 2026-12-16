"""Independent artwork adjustment preferences, previews and resumable batches."""
import copy
import json
import time
import uuid
from pathlib import Path

from PIL import Image
import artwork_adjust
import engine
from artwork_sources import fast_signature, signature
from export_naming import plan_outputs
from image_export import export_pixels, save_image

DEFAULTS = {'input': '', 'output': '', 'preview_source': '', 'limit': 0,
            'settings': copy.deepcopy(artwork_adjust.DEFAULT_SETTINGS)}


def load_preferences(service):
    value = copy.deepcopy(DEFAULTS)
    saved = service._read('adjust-preferences.json', {})
    if isinstance(saved, dict):
        value.update({key: saved[key] for key in value if key in saved})
    value['settings'] = artwork_adjust.settings_checked(value['settings'])
    return value


def _output_directory(service, value, input_folder=''):
    output = service.output_directory(value, input_folder)
    if input_folder and output in Path(input_folder).resolve().parents:
        raise ValueError('输出文件夹必须与印花文件夹分开，不能与输入目录重叠')
    return output


def _limit(value):
    return artwork_adjust._number(value, '处理数量', 0, integer=True)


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
        # Paths can become unavailable between sessions. Check only the paths
        # used by the selected operation, so single-file work stays independent.
        service.save('adjust-preferences.json', values)
        service.adjust_preferences = values
    return {'ok': True}


def _source(service, value):
    if not str(value).strip():
        raise ValueError('请选择一张印花图片或印花文件夹')
    source = Path(value).resolve()
    if source.is_dir():
        files = service.input_images(source, [])
        if not files:
            raise ValueError('印花文件夹里没有支持的图片')
        source = files[0]
    if not source.is_file() or source.suffix.lower() not in artwork_adjust.EXTENSIONS:
        raise ValueError('请选择一张支持的印花图片')
    return source


def preview(service, source, settings):
    settings = artwork_adjust.settings_checked(settings)
    source = _source(service, source)
    def work():
        stamp = signature(source)
        folder = service.root / 'artworks' / 'adjust'
        folder.mkdir(parents=True, exist_ok=True)
        token = uuid.uuid4().hex
        original_path = folder / (token + '_original.png')
        processed_path = folder / (token + '.png')
        with artwork_adjust.load_source(source) as original:
            processed, info = artwork_adjust.process_image(original, settings)
            with processed:
                if service.control.stop.is_set():
                    return
                with export_pixels(processed, settings['format']) as thumbnail:
                    thumbnail.thumbnail((1600, 1600), Image.Resampling.LANCZOS)
                    thumbnail.save(processed_path, format='PNG')
            original.thumbnail((1600, 1600), Image.Resampling.LANCZOS)
            original.save(original_path, format='PNG')
        if signature(source) != stamp:
            original_path.unlink(missing_ok=True)
            processed_path.unlink(missing_ok=True)
            raise ValueError('印花在生成预览时发生变化，请重新生成')
        if service.control.stop.is_set():
            return
        result = dict(info, source=str(source), settings=copy.deepcopy(settings),
                      url='/media/artworks/adjust/' + processed_path.name,
                      original_url='/media/artworks/adjust/' + original_path.name)
        service.update(adjust_preview=result, progress=1, total=1)
        cached = sorted(folder.glob('*.png'), key=lambda path: path.stat().st_mtime, reverse=True)
        for old in cached[32:]:
            if not old.is_symlink() and old.resolve().parent == folder.resolve():
                old.unlink(missing_ok=True)
    return service.start('adjust_preview', work)


def _remember(service, values):
    with service.lock:
        preferences = copy.deepcopy(getattr(service, 'adjust_preferences', None) or load_preferences(service))
        preferences.update(values)
        service.save('adjust-preferences.json', preferences)
        service.adjust_preferences = preferences


def batch(service, input_folder, output_folder, settings, limit=0, resume=None):
    settings = artwork_adjust.settings_checked(settings)
    limit = _limit(limit)
    images = service.input_images(
        input_folder, [],
        scan_cache=None if resume else getattr(service, 'scan_cache', None),
    )
    if not images:
        raise ValueError('印花文件夹里没有支持的图片')
    source = Path(input_folder).resolve()
    output = _output_directory(service, output_folder, source)
    # Name collisions must fail before the service starts or creates any output.
    files = [(path, *fast_signature(path)) for path in (images[:limit] if limit else images)]
    plan_outputs(files, 1, settings, engine.safe_name, source_root=source)
    with service.lock:
        service.idle_required()
    def work():
        service.close()
        if service.control.stop.is_set():
            return
        manifest = artwork_adjust.ensure_manifest(service.root)
        _remember(service, dict(input=str(source), output=str(output), settings=settings, limit=limit))
        created_at = time.strftime('%Y-%m-%d %H:%M:%S')
        def remember_history(dest, status, records):
            entry = dict(path=str(dest), name='印花调整', kind='adjust_batch', template_ids=[],
                         template_names=[], status=status, created_at=created_at, settings=settings,
                         input=str(source), output=str(output), counts={
                             'success': sum(record['status'] == '成功' for record in records.values()),
                             'failed': sum(record['status'] == '失败' for record in records.values())})
            with service.lock:
                previous = next((item for item in service.history if item['path'] == str(dest)), None)
                if previous:
                    entry['created_at'] = previous.get('created_at', created_at)
                service.history = [entry] + [item for item in service.history if item['path'] != str(dest)]
                service.save('history.json', service.history)
        def progress(n, total, name, status, dest):
            if n == 0 and not name:
                remember_history(dest, '运行中', {})
                service.update(results=[str(dest)])
            service.update(progress=n, total=total, message=f'印花调整 · {name} · {status}')
        dest, state = artwork_adjust.batch(manifest, source, output, settings, limit=limit,
                                          resume=resume, control=service.control, progress=progress)
        remember_history(dest, state['status'], state['records'])
        service.update(results=[str(dest)])
    return service.start('adjust_batch', work)


def resume(service, path):
    entry = next((item for item in service.history if item['path'] == str(path)
                  and item.get('kind') == 'adjust_batch'), None)
    if not entry:
        raise ValueError('这个印花调整批次不在本机记录中')
    state = json.loads((Path(path) / '运行状态.json').read_text(encoding='utf-8'))
    identity = state['identity']
    return batch(service, identity['input'], entry['output'], identity['settings'],
                 limit=len(identity['files']), resume=path)


def export_single(service, source, output_folder, settings):
    settings = artwork_adjust.settings_checked(settings)
    source = _source(service, source)
    output = service.output_directory(output_folder)
    files = [(source, *signature(source))]
    planned = plan_outputs(files, 1, settings, engine.safe_name, source_root=source.parent)
    name = planned[source.name]['files'][0]
    def work():
        service.close()
        stamp = signature(source)
        result, info = artwork_adjust.process_file(source, settings)
        with result:
            if signature(source) != stamp:
                raise ValueError('印花在处理时发生变化，请重新导出')
            if service.control.stop.is_set():
                return
            destination = engine.unique_dir(output, '印花调整')
            path = destination / name
            save_image(result, path, settings)
        _remember(service, dict(preview_source=str(source), output=str(output), settings=settings))
        service.update(results=[str(destination)], progress=1, total=1,
                       adjust_export=dict(info, source=str(source), path=str(path), settings=settings))
    return service.start('adjust_export', work)

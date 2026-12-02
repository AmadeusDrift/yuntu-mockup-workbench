"""Structured local automation operations over the existing workbench service."""
import base64
import copy
from io import BytesIO
from pathlib import Path

from PIL import Image

import artwork_adjust_service
import compatibility
from batch_contract import EXPORT_MODES, EXPORT_MODE_ERROR
from mcp_tools import TOOLS, TOOL_NAMES


SCHEMAS = {tool['name']: tool['inputSchema'] for tool in TOOLS}
RESULT_FIELDS = {
    'preview': ('preview', 'preview_fit', 'preview_quality'),
    'overview': ('overview',),
    'adjust_preview': ('adjust_preview',),
    'adjust_export': ('adjust_export', 'results'),
    'adjust_batch': ('results',),
}


def page(arguments):
    offset, limit = arguments.get('offset', 0), arguments.get('limit', 50)
    if type(offset) is not int or type(limit) is not int or offset < 0 or not 1 <= limit <= 200:
        raise ValueError('分页范围无效')
    return offset, limit


def paginate(items, arguments):
    offset, limit = page(arguments)
    return dict(items=items[offset:offset + limit], offset=offset, limit=limit, total=len(items))


def template_summary(template):
    report = compatibility.current(template) or {}
    return dict(template_id=template['id'], name=template['name'], path=template['path'],
                sha256=template['digest'], canvas=template.get('canvas'), scene_count=len(template['scenes']),
                compatibility=report.get('status', 'pending'))


def list_templates(service, arguments):
    query = arguments.get('query', '').casefold()
    with service.lock:
        items = [template_summary(template) for template in service.templates
                 if query in (template['name'] + ' ' + template['path']).casefold()]
    return paginate(items, arguments)


def get_template(service, arguments):
    with service.lock:
        template = copy.deepcopy(service.find(arguments['template_id']))
    return template_summary(template) | dict(scenes=template['scenes'], warnings=template.get('warnings', []),
                                             compatibility_report=compatibility.current(template))


def settings(service, overrides):
    with service.lock:
        return copy.deepcopy(service.preferences['settings']) | overrides


def scene_index(service, template_id, scene):
    if scene is None or type(scene) is int:
        return scene
    with service.lock:
        scenes = [item for item in service.find(template_id)['scenes'] if item.get('mode') != 'skip']
        for index, candidate in enumerate(scenes):
            if candidate['id'] == scene:
                return index
    raise ValueError('所选场景不存在或已跳过')


def get_operation(service, arguments):
    ident = arguments.get('operation_id')
    with service.lock:
        ident = ident or service.task.get('task_id')
        task = service.recent_operations.get(ident)
        if task is None and service.task.get('task_id') == ident:
            task = service.task
        if task is None:
            raise ValueError('该操作记录已过期，请查看最新状态')
        result = {key: task.get(key) for key in ('task_id','kind','status','progress','total','message','error')}
        if task.get('status') == 'done':
            result.update({key: copy.deepcopy(task[key]) for key in RESULT_FIELDS.get(task['kind'], ()) if key in task})
    return result


def control_operation(service, arguments):
    with service.lock:
        if service.task.get('queue_id') or service.task.get('kind') == 'batch':
            raise ValueError('生产批次请使用 control_batch')
        return service.command(arguments['action'], expected_task_id=arguments['operation_id'])


def read_preview(service, arguments):
    asset = arguments['asset']
    parts = asset.removeprefix('/media/').split('/')
    if (not asset.startswith('/media/') or len(parts) < 2 or parts[0] not in ('thumbs','previews','artworks')
            or any(part in ('', '.', '..') or '\\' in part or ':' in part for part in parts)):
        raise ValueError('请选择工作台返回的预览路径')
    root = (service.root / parts[0]).resolve()
    path = (service.root / Path(*parts)).resolve()
    if root not in path.parents or not path.is_file() or path.suffix.lower() not in ('.jpg','.jpeg','.png','.webp'):
        raise ValueError('预览不存在或已过期')
    with Image.open(path) as source, BytesIO() as output:
        transparent = 'A' in source.getbands() or 'transparency' in source.info
        with source.convert('RGBA' if transparent else 'RGB') as image:
            image.thumbnail((1000, 1000), Image.Resampling.LANCZOS)
            image.save(output, format='PNG' if transparent else 'JPEG', quality=86)
            return dict(asset=asset, width=image.width, height=image.height,
                        mimeType='image/png' if transparent else 'image/jpeg', data=base64.b64encode(output.getvalue()).decode('ascii'))


def list_batches(service, arguments):
    with service.lock:
        if arguments.get('view', 'queue') == 'history':
            return copy.deepcopy(paginate(service.history, arguments))
        queue = service.queue.summary()
        return copy.deepcopy(paginate(queue['jobs'], arguments) | {'running': queue['running']})


def get_preferences(service, _arguments):
    with service.lock:
        result = copy.deepcopy(dict(workbench=service.preferences, artwork=service.adjust_preferences,
                                    cache={'limit_bytes': service.cache.limit_bytes}))
    prefs = result['workbench']
    prefs['export_destination'] = current_export_mode(prefs)
    return result


def current_export_mode(prefs):
    return 'local' if prefs.get('export_destination') == 'local' else 'cloud'


def save_preferences(service, arguments):
    prefs = arguments['preferences']
    if arguments['section'] == 'artwork':
        return artwork_adjust_service.save_preferences(service, prefs)
    with service.lock:
        mode = prefs.get('export_destination', current_export_mode(service.preferences))
        if not isinstance(mode, str) or mode not in EXPORT_MODES:
            raise ValueError(EXPORT_MODE_ERROR)
        return service.save_preferences(dict(prefs, export_destination=mode))


def get_delivery_destinations(_service, _arguments):
    return {'modes': [{'mode': mode, 'label': label, 'auto_upload': mode == 'cloud'}
                      for mode, label in EXPORT_MODES.items()]}


def get_delivery_status(service, arguments):
    ident = arguments['export_id']
    with service.lock:
        snapshot = next((entry for entry in service.cloud.job_snapshots() if entry['exportId'] == ident), None)
    if snapshot is None:
        raise ValueError('找不到该云图导出记录')
    return snapshot


def control_delivery(service, arguments):
    ident, action = arguments['export_id'], arguments['action']
    return service.cloud.command(ident, 'retry' if action == 'continue' else action)


def batch_api(service, name, arguments):
    import batch_contract
    return getattr(batch_contract, name)(service, **arguments)


def dispatch(service, name, arguments, identity):
    schema = SCHEMAS.get(name)
    if not schema:
        raise ValueError('工作台工具不存在')
    if (not isinstance(arguments, dict) or set(arguments) - schema['properties'].keys()
            or set(schema['required']) - arguments.keys()):
        raise ValueError('工作台工具参数不完整或含未知字段')
    for key, value in arguments.items():
        choices = schema['properties'][key].get('enum')
        if choices and value not in choices:
            raise ValueError(f'{key} 仅支持：' + '、'.join(choices))
    if name == 'get_capabilities':
        return dict(workbench_version=identity['version'], api_version=1, instance_id=identity['instanceId'],
                    data_root=str(service.root), tools=TOOL_NAMES, destinations=list(EXPORT_MODES),
                    export_modes=EXPORT_MODES.copy())
    if name in ('plan_batch','submit_batch','get_batch','control_batch'):
        return batch_api(service, name, arguments)
    return OPERATIONS[name](service, arguments)


OPERATIONS = {
    'list_templates': list_templates,
    'get_template': get_template,
    'import_templates': lambda s, a: s.scan(a['paths']),
    'configure_template': lambda s, a: s.configure(a['template_id'], a['scenes']),
    'remove_template': lambda s, a: s.remove(a['template_id']),
    'list_artworks': lambda s, a: s.artworks(a['folder'], *page(a), a.get('exclude'), query=a.get('query', ''), skipped=a.get('skipped')),
    'preview_template': lambda s, a: s.preview(a['template_id'], a['source'], settings(s, a.get('settings', {})),
                                               scene_index(s, a['template_id'], a.get('scene')), a.get('draft', False)),
    'make_overview': lambda s, a: s.overview(a['template_id'], a['sources'], settings(s, a.get('settings', {})),
                                             scene_index(s, a['template_id'], a.get('scene'))),
    'preview_next_batch': lambda s, a: s.preview_next_batch(dict(id=a['template_id'], scenes=a['scenes'], mode=a['mode'],
        source=a.get('source'), input=a.get('folder'), settings=settings(s, a.get('settings', {})))),
    'read_preview': read_preview,
    'save_overview': lambda s, a: s.save_overview(a['folder'], a['operation_id']),
    'preview_artwork_adjustment': lambda s, a: artwork_adjust_service.preview(s, a['source'], a['settings']),
    'export_adjusted_artwork': lambda s, a: artwork_adjust_service.export_single(s, a['source'], a['output'], a['settings']),
    'batch_adjust_artworks': lambda s, a: artwork_adjust_service.batch(s, a['input'], a['output'], a['settings'], a.get('limit', 0)),
    'get_operation': get_operation,
    'control_operation': control_operation,
    'list_batches': list_batches,
    'arrange_queue_item': lambda s, a: s.queue.command(a['action'], a['batch_id']),
    'control_queue': lambda s, a: s.queue.command(a['action']),
    'resume_history': lambda s, a: s.resume(a['history_path']),
    'get_preferences': get_preferences,
    'save_preferences': save_preferences,
    'maintain_cache': lambda s, a: s.cache_command(a['action'], a.get('limit_bytes'), a.get('key')),
    'get_delivery_destinations': get_delivery_destinations,
    'get_delivery_status': get_delivery_status,
    'control_delivery': control_delivery,
}

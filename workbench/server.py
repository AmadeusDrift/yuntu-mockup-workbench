"""Loopback-only local UI/API. No uploads, remote scripts or cloud account needed."""
import argparse
import json
import mimetypes
import os
import subprocess
import sys
import threading
import webbrowser
import time
import uuid
from contextlib import suppress
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit, unquote

sys.path.insert(0, str(Path(__file__).resolve().parent))
import bootstrap
from backend_process import AUTOMATION_ROUTE, app_version, updating
from cloud_export import AuthExpiredUploadError, RetryableUploadError
import engine
from export_naming import NamingConflictError
from service import Service
import artwork_adjust_service


def choose(kind, filename=None):
    if kind not in ('psd', 'folder', 'image', 'images') and not (kind == 'workbook' and filename):
        raise ValueError('选择类型无效')
    command = [sys.executable, '-I', '-X', 'utf8', '-B', str(Path(__file__).with_name('choose.py')), kind]
    if filename:
        command.append(filename)
    process = subprocess.run(command, capture_output=True, encoding='utf-8')
    if process.returncode:
        raise ValueError('文件选择窗口未能打开：' + process.stderr[-500:])
    return {'paths': json.loads(process.stdout)}


def create_server(service, port=0, identity=None):
    web = Path(__file__).parent / 'web'
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def trusted(self):
            host = self.headers.get('Host', '')
            valid = {f'127.0.0.1:{self.server.server_port}', f'localhost:{self.server.server_port}'}
            origin = self.headers.get('Origin')
            return host in valid and (origin is None or origin == 'http://' + host)

        def reply(self, value, status=200):
            data = json.dumps(value, ensure_ascii=False).encode('utf-8')
            self.send_response(status)
            self.send_header('Content-Type', 'application/json; charset=utf-8')
            self.send_header('Content-Length', str(len(data)))
            self.send_header('Cache-Control', 'no-store')
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            if not self.trusted():
                return self.reply({'error': '仅允许本机工作台访问'}, 403)
            route = unquote(urlsplit(self.path).path)
            if route == '/api/health' and identity:
                return self.reply(dict(identity, stopping=service.shutting_down))
            if route == '/api/state':
                return self.reply(service.state())
            if route == '/api/progress':
                return self.reply(service.progress_state())
            if route == '/api/task':
                return self.reply(service.task_state())
            if route == '/api/adjust/template-slots':
                return self.reply(artwork_adjust_service.template_slots(service))
            if route == '/api/artwork-thumb':
                qs = parse_qs(urlsplit(self.path).query)
                key = qs.get('key', [''])[0]
                epoch_raw = qs.get('epoch', [None])[0]
                epoch = None
                if epoch_raw is not None:
                    try:
                        epoch = int(epoch_raw)
                    except ValueError:
                        return self.reply({'error': '缩略图参数无效'}, 400)
                content, status = service.get_artwork_thumbnail(key, epoch=epoch)
                if status != 200 or content is None:
                    if status == 409:
                        msg = '缩略图请求已过期'
                    elif status == 404:
                        msg = '缩略图不存在'
                    elif status == 413:
                        msg = '图片像素超过安全上限'
                    else:
                        msg = '图片无法读取'
                    return self.reply({'error': msg}, status)
                self.send_response(200)
                self.send_header('Content-Type', 'image/png')
                self.send_header('Content-Length', str(len(content)))
                self.send_header('Cache-Control', 'public, max-age=31536000, immutable')
                self.send_header('X-Content-Type-Options', 'nosniff')
                self.end_headers()
                self.wfile.write(content)
                return
            if route.startswith('/media/'):
                root = service.root
                relative = route[len('/media/'):]
                if relative.split('/')[0] not in ('thumbs', 'previews', 'artworks'):
                    return self.reply({'error': '文件不存在'}, 404)
            else:
                root = web
                relative = 'index.html' if route == '/' else route.lstrip('/')
            target = (root / relative).resolve()
            if root.resolve() not in target.parents or not target.is_file():
                return self.reply({'error': '文件不存在'}, 404)
            content = target.read_bytes()
            mime = mimetypes.guess_type(str(target))[0] or 'application/octet-stream'
            self.send_response(200)
            self.send_header('Content-Type', mime + ('; charset=utf-8' if mime.startswith('text/') or mime.endswith('javascript') else ''))
            self.send_header('Content-Length', str(len(content)))
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.send_header('Content-Security-Policy', "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; script-src 'self'; connect-src 'self'; frame-ancestors 'none'")
            self.end_headers()
            self.wfile.write(content)

        def do_POST(self):
            if not self.trusted() or self.headers.get('X-Workbench') != '1':
                return self.reply({'error': '仅允许从工作台页面操作'}, 403)
            try:
                length = int(self.headers.get('Content-Length', '0'))
                if not 0 < length <= 2 * 1024**2:
                    raise ValueError('请求大小无效')
                data = json.loads(self.rfile.read(length))
                route = urlsplit(self.path).path
                if route == '/api/backend/stop' or route.startswith(AUTOMATION_ROUTE):
                    if not identity or self.headers.get('X-Workbench-Instance') != identity['instanceId']:
                        return self.reply({'error': '工作台后台已更换，请重新连接'}, 409)
                    if route == '/api/backend/stop':
                        schedule_shutdown(service, self.server)
                        result = {'ok': True}
                    else:
                        from automation_api import dispatch
                        result = dispatch(service, route.removeprefix(AUTOMATION_ROUTE), data, identity)
                elif route == '/api/choose':
                    result = choose(data['kind'])
                elif route == '/api/scan':
                    result = service.scan(data['paths'])
                elif route == '/api/template':
                    result = service.configure(data['id'], data['scenes'])
                elif route == '/api/template/quality':
                    result = service.ensure_template_quality(data['id'])
                elif route == '/api/preview':
                    result = service.preview(data['id'], data['source'], data['settings'], data.get('scene'), data.get('draft', False))
                elif route == '/api/queue/preview':
                    result = service.preview_next_batch(data)
                elif route == '/api/adjust/preferences':
                    result = artwork_adjust_service.save_preferences(service, data)
                elif route == '/api/adjust/preview':
                    result = artwork_adjust_service.preview(service, data['source'], data['settings'])
                elif route == '/api/adjust/batch':
                    result = artwork_adjust_service.batch(service, data['input'], data['output'], data['settings'], data.get('limit', 0))
                elif route == '/api/adjust/export':
                    result = artwork_adjust_service.export_single(service, data['source'], data['output'], data['settings'])
                elif route == '/api/adjust/rename-preview':
                    result = artwork_adjust_service.rename_preview(service, data)
                elif route == '/api/adjust/template-slots':
                    result = artwork_adjust_service.template_slots(service)
                elif route == '/api/editor':
                    result = service.editor(data['id'], data['source'], data['settings'], data.get('scene',0))
                elif route == '/api/overview':
                    result = service.overview(data['id'],data['sources'],data['settings'],data.get('scene'))
                elif route == '/api/save-overview':
                    result = service.save_overview(data['folder'])
                elif route == '/api/batch':
                    result = service.batch(data['ids'], data['input'], data.get('output', ''), data['settings'],
                                           data.get('limit', 0), scene_selection=data.get('scene_selection'), nas=data.get('nas'), cloud=data.get('cloud'),
                                           excluded_paths=data.get('excluded_paths'), name_overrides=data.get('name_overrides'))
                elif route == '/api/batch/preflight':
                    result = service.preflight(data)
                elif route == '/api/naming/preflight':
                    result = service.naming_preflight(data)
                elif route in ('/api/batch/delete-preview', '/api/batch/delete'):
                    preview = route.endswith('-preview')
                    fields = {'path'} if preview else {'path', 'token'}
                    if not isinstance(data, dict) or set(data) != fields or any(not isinstance(data[k], str) for k in fields):
                        raise ValueError('请从本机批次记录预览并确认清理范围')
                    result = (service.batch_cleanup.preview(data['path']) if preview else
                              service.batch_cleanup.delete(data['path'], data['token']))
                elif route == '/api/batch/retry-failed':
                    if not isinstance(data, dict) or set(data) != {'path'} or not isinstance(data['path'], str):
                        raise ValueError('请从批次记录选择原批次重跑失败项')
                    result = service.retry_failed(data['path'])
                elif route == '/api/cloud/operators':
                    result = service.cloud.operators()
                elif route == '/api/cloud/groups':
                    result = {'groups':service.cloud.groups(data['operatorId'])}
                elif route == '/api/cloud/preview':
                    plan = service.prepare_batch(data['ids'], data['input'], data.get('output',''), data['settings'], data.get('limit',0),
                                                 data.get('scene_selection'), cloud=data['cloud'],
                                                 excluded_paths=data.get('excluded_paths'), name_overrides=data.get('name_overrides'))
                    rows = plan['cloud']['rows']
                    result = dict(skuCount=len({r['sku'] for r in rows}), imageCount=len(rows), examples=rows[:9])
                elif route == '/api/cloud/control':
                    result = service.cloud.command(data['exportId'], data['action'])
                elif route == '/api/nas/locations':
                    result = service.nas.locations()
                elif route == '/api/nas/preview':
                    plan = service.prepare_batch(data['ids'], data['input'], '', data['settings'],
                                                 data.get('limit', 0), data.get('scene_selection'), nas=data['nas'],
                                                 excluded_paths=data.get('excluded_paths'), name_overrides=data.get('name_overrides'))
                    nas = plan['nas']
                    directory = service.nas.allocate(nas, reserve=False)
                    result = dict(**directory, archiveDate=nas['archiveDate'], parentDirectory=nas['parentDirectory'], product=nas['product'],
                                  skuCount=len({r['sku'] for r in nas['rows']}), imageCount=len(nas['rows']),
                                  partCount=nas.get('partCount', 1), examples=nas['rows'][:9])
                elif route == '/api/nas/status':
                    result = service.nas.status(data['exportId'], include_items=data.get('includeItems') is True)
                elif route == '/api/nas/retry':
                    result = service.nas.retry(data['exportId'])
                elif route == '/api/nas/retry-cleanup':
                    result = service.nas.retry_cleanup(data['exportId'])
                elif route == '/api/nas/control':
                    result = service.nas.control_upload(data['exportId'], data['action'])
                elif route == '/api/nas/open-workbook':
                    result = service.nas.open_workbook(data['exportId'])
                elif route == '/api/nas/save-workbook':
                    result = service.nas.save_workbook(data['exportId'],
                                                       lambda name: next(iter(choose('workbook', name)['paths']), None))
                elif route == '/api/nas/open-folder':
                    result = service.nas.open_directory(data['exportId'])
                elif route == '/api/queue/add':
                    result = service.queue.add(data)
                elif route == '/api/queue/control':
                    result = service.queue.command(data['action'], data.get('id'))
                elif route == '/api/control':
                    result = service.command(data['action'], data.get('queue_id'), data.get('task_id'))
                elif route == '/api/resume':
                    result = service.resume(data['path'])
                elif route == '/api/cache':
                    result = service.cache_command(data['action'], data.get('limit_bytes'), data.get('key'))
                elif route == '/api/remove-template':
                    result = service.remove(data['id'])
                elif route == '/api/artworks':
                    result = service.artworks(
                        data['folder'], data.get('offset', 0), data.get('limit', 40), data.get('exclude'),
                        query=data.get('query', ''), skipped=data.get('skipped'),
                        recursive=data.get('recursive', True),
                        exclude_junk_dirs=data.get('exclude_junk_dirs', False),
                        junk_dir_keywords=data.get('junk_dir_keywords'),
                        prefer_png_over_jpg=data.get('prefer_png_over_jpg', False),
                        restored_duplicates=data.get('restored_duplicates'),
                        defer_thumbs=data.get('defer_thumbs', True),
                        refresh=data.get('refresh', False),
                    )
                elif route == '/api/overview-invert':
                    result = service.invert_overview_selection(
                        data['folder'], data.get('exclude'), data['added'], data['selected'],
                        recursive=data.get('recursive', True),
                        exclude_junk_dirs=data.get('exclude_junk_dirs', False),
                        junk_dir_keywords=data.get('junk_dir_keywords'),
                        prefer_png_over_jpg=data.get('prefer_png_over_jpg', False),
                        restored_duplicates=data.get('restored_duplicates'),
                    )
                elif route == '/api/preferences':
                    result = service.save_preferences(data)
                elif route == '/api/open-output':
                    result = service.open_output(data['path'])
                elif route == '/api/open-artwork-folder':
                    result = service.open_artwork_folder(data.get('input', ''), data['path'])
                else:
                    return self.reply({'error': '接口不存在'}, 404)
                self.reply(result)
            except NamingConflictError as exc:
                self.reply({'error': str(exc), 'code': 'naming_conflict', 'conflicts': exc.conflicts}, 400)
            except (ValueError, KeyError, OSError, TypeError, RetryableUploadError, AuthExpiredUploadError) as exc:
                self.reply({'error': str(exc)}, 400)
    return ThreadingHTTPServer(('127.0.0.1', port), Handler)


def finish_shutdown(service, server, timeout=180.0):
    now = time.monotonic()
    deadline = now + timeout
    proc_timeout = min(timeout, float(getattr(service.cloud, 'process_exit_timeout', 10.0)))
    proc_deadline = now + proc_timeout
    while True:
        with service.lock:
            busy = bool(
                service.control
                or service.nas.uploading
                or service.cloud.active
                or service.nas.cleanup_threads
                or getattr(service.cloud, 'cleanup_threads', None)
            )
            has_proc = getattr(service.cloud, 'process', None) is not None
        if not busy and not has_proc:
            break
        current = time.monotonic()
        if has_proc and current >= proc_deadline:
            if hasattr(service.cloud, '_cleanup_process'):
                with suppress(Exception):
                    service.cloud._cleanup_process()
        if current >= deadline:
            if hasattr(service.cloud, '_cleanup_process'):
                with suppress(Exception):
                    service.cloud._cleanup_process()
            break
        time.sleep(.1)
    server.shutdown()


def schedule_shutdown(service, server):
    with service.lock:
        if not getattr(server, 'stop_scheduled', False):
            service.command('shutdown')
            server.stop_scheduled = True
            threading.Thread(target=finish_shutdown, args=(service, server), daemon=True).start()


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--port', type=int, default=0)
    parser.add_argument('--no-open', action='store_true')
    parser.add_argument('--data-root', type=Path, default=bootstrap.ROOT / 'data')
    parser.add_argument('--desktop', action='store_true')
    parser.add_argument('--managed', action='store_true')
    parser.add_argument('--app-version', default=app_version())
    args = parser.parse_args()
    if args.managed and updating(args.data_root):
        raise SystemExit(0)
    from parallel_batch import batch_lock
    args.data_root.mkdir(parents=True, exist_ok=True)
    instance = batch_lock(args.data_root)
    try:
        instance.__enter__()
    except ValueError:
        if args.managed:
            raise SystemExit(0)
        previous = json.loads((args.data_root / 'server.json').read_text(encoding='utf-8'))['url']
        print(previous, flush=True)
        if not args.no_open:
            webbrowser.open(previous)
        raise SystemExit(0)
    server = None
    app = None
    try:
        app = Service(args.data_root.resolve())
        identity = dict(instanceId=uuid.uuid4().hex, pid=os.getpid(), dataRoot=str(app.root), version=args.app_version)
        server = create_server(app, args.port, identity)
        url = f'http://127.0.0.1:{server.server_port}'
        identity['url'] = url
        engine.write_json(app.root / 'server.json', identity)
        print(url, flush=True)
        if args.desktop:
            def desktop_lifecycle():
                # The owning desktop process keeps stdin open; EOF also handles crashes.
                sys.stdin.readline()
                app.command('shutdown')
                finish_shutdown(app, server)
            threading.Thread(target=desktop_lifecycle, daemon=True, name='desktop-lifecycle').start()
        if args.managed:
            def watch_update():
                while not updating(app.root):
                    time.sleep(.5)
                schedule_shutdown(app, server)
            threading.Thread(target=watch_update, daemon=True, name='workbench-update-monitor').start()
        if not args.no_open:
            threading.Timer(0.5, lambda: webbrowser.open(url)).start()
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        if app:
            app.cloud.stop(closing=True)
            app.nas.shutdown()
            app.shutdown_pools()
            app.close()
        if server:
            server.server_close()
        instance.__exit__(None, None, None)

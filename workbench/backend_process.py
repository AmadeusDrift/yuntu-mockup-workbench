"""Find or start the single local worker for a desktop configuration directory."""
import argparse
import json
import os
import re
import subprocess
import sys
import time
import uuid
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener


ROOT = Path(__file__).resolve().parent
APP_ROOT = ROOT.parent
EXECUTABLE = APP_ROOT.parent.parent / '套图工作台.exe'
AUTOMATION_ROUTE = '/api/automation/v1/'
LOCAL = build_opener(ProxyHandler({}))
INSTALL_UPDATE_MARKER = '.workbench-mcp-update.json'


def app_version():
    packaged = APP_ROOT / 'package.json'
    path = packaged if packaged.is_file() else ROOT / 'desktop/package.json'
    return json.loads(path.read_text(encoding='utf-8'))['version']


def default_data_root():
    if os.name == 'nt':
        import winreg
        try:
            key_path = r'Software\Microsoft\Windows\CurrentVersion\Uninstall\YuntuMockupWorkbench'
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path) as key:
                location, _ = winreg.QueryValueEx(key, 'InstallLocation')
                profile, _ = winreg.QueryValueEx(key, 'DataLocation')
            if Path(location).resolve() == EXECUTABLE.parent and Path(profile).is_absolute():
                return Path(profile).resolve()
        except (OSError, TypeError, ValueError):
            pass
    base = Path(os.environ.get('APPDATA', Path.home() / 'AppData/Roaming'))
    return (base / '套图工作台').resolve()


def request(backend, route, data=None, *, timeout=8):
    url = backend['url']
    if not re.fullmatch(r'http://127\.0\.0\.1:[1-9][0-9]{0,4}', url) or not route.startswith('/api/'):
        raise ValueError('后台地址无效')
    body = None if data is None else json.dumps(data, ensure_ascii=False).encode('utf-8')
    headers = {'X-Workbench': '1', 'X-Workbench-Instance': backend['instanceId'],
               'Content-Type': 'application/json; charset=utf-8'}
    try:
        with LOCAL.open(Request(url + route, data=body, headers=headers), timeout=timeout) as response:
            return json.load(response)
    except HTTPError as exc:
        with exc:
            try:
                message = json.load(exc).get('error')
            except (AttributeError, ValueError):
                message = None
        raise RuntimeError(message or f'工作台请求失败（HTTP {exc.code}）') from exc


def discover(data_root):
    root = Path(data_root).resolve()
    try:
        record = json.loads((root / 'server.json').read_text(encoding='utf-8'))
        if (Path(record['dataRoot']).resolve() != root or type(record['pid']) is not int
                or not re.fullmatch('[a-f0-9]{32}', record['instanceId'])):
            return None
        health = request(record, '/api/health', timeout=.75)
        if all(health[key] == record[key] for key in ('url', 'dataRoot', 'instanceId', 'pid', 'version')):
            return health
    except (OSError, ValueError, KeyError, TypeError, RuntimeError):
        return None
    return None


def active_marker(path):
    try:
        marker = json.loads(path.read_text(encoding='utf-8'))
        return marker['until'] > time.time()
    except (OSError, ValueError, TypeError, KeyError):
        return False


def updating(data_root):
    return (active_marker(Path(data_root) / 'backend-update.json')
            or EXECUTABLE.is_file() and active_marker(EXECUTABLE.parent / INSTALL_UPDATE_MARKER))


def write_marker(path):
    temporary = path.with_name(f'.backend-update-{uuid.uuid4().hex}')
    try:
        temporary.write_text(json.dumps({'until': time.time() + 600}), encoding='utf-8')
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def hold_update(data_root, *, install_root=None):
    root = Path(data_root)
    root.mkdir(parents=True, exist_ok=True)
    write_marker(root / 'backend-update.json')
    if install_root and Path(install_root).is_dir():
        write_marker(Path(install_root) / INSTALL_UPDATE_MARKER)


def release_update(data_root, *, install_root=None):
    (Path(data_root) / 'backend-update.json').unlink(missing_ok=True)
    if install_root:
        (Path(install_root) / INSTALL_UPDATE_MARKER).unlink(missing_ok=True)


def start(data_root, version):
    runtime_root = APP_ROOT / 'python'
    command = [sys.executable, '-I', '-B', str(ROOT / 'server.py'), '--no-open', '--managed',
               '--data-root', str(data_root), '--app-version', version]
    env = dict(os.environ, PYTHONIOENCODING='utf-8')
    if runtime_root.is_dir():
        env.update(MOCKUP_RUNTIME_ROOT=str(runtime_root), MOCKUP_NODE=str(EXECUTABLE))
    options = {'creationflags': subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == 'nt' else {'start_new_session': True}
    with (data_root / 'backend.log').open('ab') as log:
        return subprocess.Popen(command, cwd=APP_ROOT, env=env, stdin=subprocess.DEVNULL,
                                stdout=log, stderr=log, close_fds=True, **options)


def ensure_backend(data_root, version, *, timeout=45):
    root = Path(data_root).resolve()
    deadline = time.monotonic() + timeout
    child = None
    next_start = 0
    root.mkdir(parents=True, exist_ok=True)
    while time.monotonic() < deadline:
        if updating(root):
            raise RuntimeError('套图工作台正在更新，请稍后重新连接。')
        backend = discover(root)
        if backend:
            if backend['version'] != version:
                raise RuntimeError(f"已有工作台 {backend['version']} 正在使用该数据目录，请先退出后台再连接 {version}。")
            if not backend.get('stopping'):
                return backend
        elif time.monotonic() >= next_start and (child is None or child.poll() is not None):
            if (EXECUTABLE.parent / '.workbench-update.json').is_file():
                raise RuntimeError('工作台更新尚未完成，请先完成安装。')
            child = start(root, version)
            next_start = time.monotonic() + 1
        time.sleep(.15)
    raise RuntimeError(f'工作台后台启动超时，请检查 {root / "backend.log"}')


def stop_backend(data_root, *, timeout=300):
    backend = discover(data_root)
    if not backend:
        return {'ok': True}
    if not backend.get('stopping'):
        request(backend, '/api/backend/stop', {})
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        current = discover(data_root)
        if current and current['instanceId'] != backend['instanceId'] or not current and not process_alive(backend['pid']):
            return {'ok': True}
        time.sleep(.2)
    raise RuntimeError('工作台仍在保存批次，请稍后再次退出或更新。')


def process_alive(pid):
    if os.name != 'nt':
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        return True
    import ctypes
    from ctypes import wintypes
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    handle = kernel.OpenProcess(0x00100000, False, pid)
    if not handle:
        return ctypes.get_last_error() == 5
    try:
        return kernel.WaitForSingleObject(handle, 0) != 0
    finally:
        kernel.CloseHandle(handle)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--data-root', type=Path)
    parser.add_argument('--version')
    parser.add_argument('--stop', action='store_true')
    parser.add_argument('--for-update', action='store_true')
    parser.add_argument('--clear-update', action='store_true')
    parser.add_argument('--resolve-data-root', action='store_true')
    args = parser.parse_args()
    root = args.data_root.resolve() if args.data_root else default_data_root()
    if args.resolve_data_root:
        result = {'dataRoot': str(root)}
    elif args.clear_update:
        release_update(root, install_root=EXECUTABLE.parent)
        result = {'ok': True}
    elif args.stop:
        if args.for_update:
            hold_update(root, install_root=EXECUTABLE.parent if EXECUTABLE.is_file() else None)
        try:
            result = stop_backend(root)
        except Exception:
            if args.for_update:
                release_update(root, install_root=EXECUTABLE.parent)
            raise
    else:
        result = ensure_backend(root, args.version or app_version())
    print(json.dumps(result, ensure_ascii=True), flush=True)


if __name__ == '__main__':
    main()

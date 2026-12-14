"""Find or start the single local worker for a desktop configuration directory."""
import argparse
from contextlib import contextmanager, nullcontext
import hashlib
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
HANDOFF_UPDATE_TTL = 45
INSTALL_UPDATE_TTL = 600
_SENSITIVE_KEY_PART = (
    r'[a-z0-9_-]*(?:proxy-authorization|authorization|set-cookie|cookie|'
    r'password|passwd|pwd|secret|token|api[_-]?key|access[_-]?key|'
    r'private[_-]?key|signature|credential|auth)[a-z0-9_-]*'
)
_JSON_SENSITIVE_RE = re.compile(
    rf'((?:\\?["\']){_SENSITIVE_KEY_PART}(?:\\?["\'])\s*[:=]\s*)'
    r'(?:"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'|\\"(?:\\\\.|[^"\\])*\\"|[^\s,}\]]+)',
    re.IGNORECASE,
)
_SENSITIVE_HEADER_RE = re.compile(
    r'(?<!["\'])\b(proxy-authorization|authorization|set-cookie|cookie)(\s*[:=]\s*)([^\r\n]+)',
    re.IGNORECASE,
)
_KV_SENSITIVE_RE = re.compile(
    rf'(?<!["\'])\b({_SENSITIVE_KEY_PART})(\s*[:=]\s*)'
    r'(?:"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'|[^\s,;&}\]]+)'
    r'|\b(bearer|basic|oauth|signature)(\s+)([^\r\n]+)',
    re.IGNORECASE,
)


def configure_stdio():
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, 'reconfigure', None)
        if callable(reconfigure):
            try:
                reconfigure(encoding='utf-8', errors='replace')
            except Exception:
                pass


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


def read_marker(path):
    try:
        marker = json.loads(Path(path).read_text(encoding='utf-8'))
        if not isinstance(marker, dict):
            return None
        until = marker['until']
        if not isinstance(until, (int, float)) or isinstance(until, bool):
            return None
        return marker
    except (OSError, ValueError, TypeError, KeyError):
        return None


def active_marker(path):
    path = Path(path)
    marker = read_marker(path)
    if marker is None:
        return False
    if marker['until'] <= time.time():
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
        return False
    if 'pid' in marker and marker['pid'] is not None:
        pid = marker['pid']
        if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0 or not process_alive(pid):
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
            return False
    return True


def find_live_update_owner(data_root, *, install_root=None, exclude_pid=None):
    now = time.time()
    paths = [Path(data_root) / 'backend-update.json']
    if install_root:
        paths.append(Path(install_root) / INSTALL_UPDATE_MARKER)
    for path in paths:
        marker = read_marker(path)
        if marker is None or marker['until'] <= now:
            continue
        pid = marker.get('pid')
        if isinstance(pid, int) and not isinstance(pid, bool) and pid > 0:
            if exclude_pid is not None and pid == exclude_pid:
                continue
            if process_alive(pid):
                return pid
    return None


def has_update_marker(data_root, *, install_root=None):
    if (Path(data_root) / 'backend-update.json').is_file():
        return True
    if install_root and (Path(install_root) / INSTALL_UPDATE_MARKER).is_file():
        return True
    return False


def updating(data_root):
    profile_active = active_marker(Path(data_root) / 'backend-update.json')
    install_active = EXECUTABLE.is_file() and active_marker(EXECUTABLE.parent / INSTALL_UPDATE_MARKER)
    return profile_active or install_active


@contextmanager
def update_mutex(target):
    if target is None or os.name != 'nt':
        yield
        return
    import msvcrt
    target_path = Path(os.path.abspath(target))
    target_path.parent.mkdir(parents=True, exist_ok=True)
    name = '.yuntu-update-lock-' + hashlib.sha256(str(target_path).casefold().encode()).hexdigest()[:16] + '.lock'
    with (target_path.parent / name).open('a+b') as stream:
        stream.seek(0)
        stream.write(b'0')
        stream.flush()
        stream.seek(0)
        try:
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            raise RuntimeError('套图工作台正在更新，请稍后重试。') from exc
        try:
            yield
        finally:
            stream.seek(0)
            msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)


def probe_update_mutex_free(target):
    if target is None or os.name != 'nt':
        return True
    target_path = Path(os.path.abspath(target))
    if not target_path.parent.is_dir():
        return True
    try:
        with update_mutex(target_path):
            return True
    except RuntimeError:
        return False


def write_marker(path, *, ttl=INSTALL_UPDATE_TTL, pid=None, phase=None):
    payload = {'until': time.time() + ttl}
    if isinstance(pid, int) and not isinstance(pid, bool) and pid > 0:
        payload['pid'] = pid
    if phase:
        payload['phase'] = str(phase)
    temporary = path.with_name(f'.backend-update-{uuid.uuid4().hex}')
    try:
        temporary.write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-8')
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def hold_update(
    data_root,
    *,
    install_root=None,
    ttl=INSTALL_UPDATE_TTL,
    pid=None,
    phase=None,
    enforce_owner=True,
    allowed_owner_pid=None,
    acquire_mutex=True,
):
    root = Path(data_root)
    mutex_target = Path(install_root) if (install_root and Path(install_root).is_dir()) else None
    lock_ctx = update_mutex(mutex_target) if (acquire_mutex and mutex_target is not None) else nullcontext()
    with lock_ctx:
        if enforce_owner:
            allowed = {p for p in (pid, allowed_owner_pid) if isinstance(p, int) and not isinstance(p, bool) and p > 0}
            live_owner = find_live_update_owner(root, install_root=install_root)
            if live_owner is not None and live_owner not in allowed:
                raise RuntimeError('套图工作台正在更新，请稍后重试。')
        root.mkdir(parents=True, exist_ok=True)
        write_marker(root / 'backend-update.json', ttl=ttl, pid=pid, phase=phase)
        if install_root and Path(install_root).is_dir():
            write_marker(Path(install_root) / INSTALL_UPDATE_MARKER, ttl=ttl, pid=pid, phase=phase)


def release_marker(path, *, owner_pid=None, allow_unowned=True):
    path = Path(path)
    if not path.exists():
        return True
    if owner_pid is None:
        path.unlink(missing_ok=True)
        return True
    marker = read_marker(path)
    if marker is None or marker['until'] <= time.time():
        path.unlink(missing_ok=True)
        return True
    existing_pid = marker.get('pid')
    if isinstance(existing_pid, int) and not isinstance(existing_pid, bool) and existing_pid > 0:
        if existing_pid != owner_pid and process_alive(existing_pid):
            return False
        path.unlink(missing_ok=True)
        return True
    if allow_unowned:
        path.unlink(missing_ok=True)
        return True
    return False


def release_update(data_root, *, install_root=None, owner_pid=None, allow_unowned=True):
    released = release_marker(Path(data_root) / 'backend-update.json', owner_pid=owner_pid, allow_unowned=allow_unowned)
    if install_root:
        install_released = release_marker(
            Path(install_root) / INSTALL_UPDATE_MARKER,
            owner_pid=owner_pid,
            allow_unowned=allow_unowned,
        )
        released = released and install_released
    return released


def _sanitize_log_line(line):
    text = _JSON_SENSITIVE_RE.sub(lambda m: f'{m.group(1)}"[REDACTED]"', line)
    text = _SENSITIVE_HEADER_RE.sub(lambda m: f'{m.group(1)}{m.group(2)}[REDACTED]', text)
    def replace_kv(match):
        if match.group(1) is not None:
            return f'{match.group(1)}{match.group(2)}[REDACTED]'
        return f'{match.group(3)}{match.group(4)}[REDACTED]'
    text = _KV_SENSITIVE_RE.sub(replace_kv, text)
    return text.strip()


def read_log_tail_summary(log_path, *, start_offset=None, max_lines=5, max_chars=360):
    path = Path(log_path)
    if not path.is_file():
        return ''
    try:
        size = path.stat().st_size
        if size <= 0:
            return ''
        window = 8192
        truncated = False
        if start_offset is not None:
            if size <= start_offset:
                return ''
            if size - start_offset > window:
                offset = size - window
                truncated = True
            else:
                offset = start_offset
        else:
            if size > window:
                offset = size - window
                truncated = True
            else:
                offset = 0
        with path.open('rb') as stream:
            stream.seek(offset)
            raw = stream.read(size - offset)
    except OSError:
        return ''
    text = raw.decode('utf-8', errors='replace').replace('\r\n', '\n')
    if truncated:
        if '\n' in text:
            text = text.split('\n', 1)[1]
        else:
            return ''
    raw_lines = text.split('\n')
    last_tb = -1
    for index, line in enumerate(raw_lines):
        if line.strip().startswith('Traceback (most recent call last):'):
            last_tb = index
    selected = []
    if last_tb >= 0:
        for line in raw_lines[last_tb + 1:]:
            stripped = line.strip()
            if not stripped or re.fullmatch(r'[~^]+', stripped):
                continue
            if line[:1].isspace() or stripped.startswith('File "') or stripped.startswith('During handling of the above exception'):
                continue
            selected.append(_sanitize_log_line(stripped))
        selected = selected[-max_lines:]
    if not selected:
        cleaned = [_sanitize_log_line(line) for line in raw_lines]
        cleaned = [line for line in cleaned if line and not re.fullmatch(r'[~^]+', line)]
        selected = cleaned[-max_lines:]
    if not selected:
        return ''
    summary = ' | '.join(selected)
    if len(summary) > max_chars:
        summary = summary[:max_chars - 1].rstrip() + '…'
    return summary


def start(data_root, version):
    runtime_root = APP_ROOT / 'python'
    command = [sys.executable, '-I', '-X', 'utf8', '-B', str(ROOT / 'server.py'), '--no-open', '--managed',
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
    log_path = root / 'backend.log'
    launch_log_offset = None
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
            if launch_log_offset is None:
                try:
                    launch_log_offset = log_path.stat().st_size if log_path.is_file() else 0
                except OSError:
                    launch_log_offset = 0
            child = start(root, version)
            next_start = time.monotonic() + 1
        time.sleep(.15)
    summary = read_log_tail_summary(log_path, start_offset=launch_log_offset) if launch_log_offset is not None else ''
    if summary:
        raise RuntimeError(f'工作台后台启动超时，请检查 {log_path}\n最近日志：{summary}')
    raise RuntimeError(f'工作台后台启动超时，请检查 {log_path}')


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
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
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
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    STILL_ACTIVE = 259
    ERROR_ACCESS_DENIED = 5
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
    kernel.GetExitCodeProcess.restype = wintypes.BOOL
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    handle = kernel.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return ctypes.get_last_error() == ERROR_ACCESS_DENIED
    try:
        exit_code = wintypes.DWORD()
        if not kernel.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
            return False
        return exit_code.value == STILL_ACTIVE
    finally:
        kernel.CloseHandle(handle)


def main():
    configure_stdio()
    parser = argparse.ArgumentParser()
    parser.add_argument('--data-root', type=Path)
    parser.add_argument('--version')
    parser.add_argument('--stop', action='store_true')
    parser.add_argument('--for-update', action='store_true')
    parser.add_argument('--hold-update', action='store_true')
    parser.add_argument('--update-pid', type=int)
    parser.add_argument('--update-ttl', type=float)
    parser.add_argument('--update-phase')
    parser.add_argument('--clear-update', action='store_true')
    parser.add_argument('--resolve-data-root', action='store_true')
    args = parser.parse_args()
    root = args.data_root.resolve() if args.data_root else default_data_root()
    install_root = EXECUTABLE.parent if EXECUTABLE.is_file() else None
    if args.resolve_data_root:
        result = {'dataRoot': str(root)}
    elif args.clear_update:
        allow_unowned = probe_update_mutex_free(install_root)
        owner_pid = args.update_pid if args.update_pid is not None else os.getpid()
        release_update(
            root,
            install_root=install_root,
            owner_pid=owner_pid,
            allow_unowned=allow_unowned,
        )
        result = {'ok': True}
    elif args.hold_update:
        ttl = args.update_ttl if args.update_ttl is not None else INSTALL_UPDATE_TTL
        hold_update(
            root,
            install_root=install_root,
            ttl=ttl,
            pid=args.update_pid,
            phase=args.update_phase or 'installer',
            enforce_owner=True,
        )
        result = {'ok': True}
    elif args.stop:
        acquired = False
        if args.for_update:
            default_ttl = INSTALL_UPDATE_TTL if args.update_pid else HANDOFF_UPDATE_TTL
            default_phase = 'stopping' if args.update_pid else 'handoff'
            ttl = args.update_ttl if args.update_ttl is not None else default_ttl
            hold_update(
                root,
                install_root=install_root,
                ttl=ttl,
                pid=args.update_pid,
                phase=args.update_phase or default_phase,
                enforce_owner=True,
            )
            acquired = True
        try:
            result = stop_backend(root)
        except Exception:
            if acquired:
                release_update(
                    root,
                    install_root=install_root,
                    owner_pid=args.update_pid,
                    allow_unowned=args.update_pid is None,
                )
            raise
    else:
        result = ensure_backend(root, args.version or app_version())
    print(json.dumps(result, ensure_ascii=True), flush=True)


if __name__ == '__main__':
    main()

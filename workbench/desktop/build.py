"""Offline Windows desktop distribution using the already cached official binaries."""
import argparse
import hashlib
import importlib.metadata
import json
import os
import shutil
import stat
import subprocess
import sys
import uuid
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import bootstrap
from PIL import Image, ImageDraw

VERSION = json.loads((Path(__file__).parent / 'package.json').read_text(encoding='utf-8'))['version']
project = bootstrap.ROOT.parent
release = project / 'release'
stage = release / ('套图工作台-v' + VERSION)
app_root = stage / 'resources' / 'app'

EXCLUDED_SOURCE_DIRS = frozenset({'data', '__pycache__', 'native-src', 'target', '.git'})
NATIVE_IGNORED_SUFFIXES = frozenset({'.pdb', '.lib', '.exp', '.def', '.tmp'})
NATIVE_IGNORE_PATTERNS = ('__pycache__', '*.pyc', '*.pdb', '*.lib', '*.exp', '*.def', '*.tmp')


def icon(destination):
    image = Image.new('RGBA', (256, 256), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle((2, 2, 254, 254), radius=55, fill='#2163ff')
    for x, y in ((53, 48), (136, 48), (53, 136), (136, 136)):
        draw.rounded_rectangle((x, y, x+68, y+73), radius=8, fill='white')
        draw.rectangle((x+8, y+9, x+60, y+49), fill='#b6d3ff')
        draw.polygon([(x+8,y+49),(x+29,y+25),(x+41,y+39),(x+50,y+30),(x+60,y+49)],fill='#4385ff')
    image.save(destination, sizes=[(16,16),(24,24),(32,32),(48,48),(64,64),(128,128),(256,256)])


def mcp_dependencies(vendor):
    locked = dict(line.split('==',1) for line in (project/'requirements-mcp.txt').read_text(encoding='utf-8').splitlines()
                  if line and not line.startswith('#'))
    distributions = list(importlib.metadata.distributions(path=[str(vendor)]))
    found = {d.metadata['Name'].lower().replace('_','-'): d.version for d in distributions}
    if locked != found or len(locked) != len(distributions):
        raise ValueError('MCP 运行依赖目录须与 requirements-mcp.txt 一致，请使用 --mcp-vendor 指定。')


def path_is_inside(candidate, ancestor):
    try:
        Path(candidate).resolve().relative_to(Path(ancestor).resolve())
        return True
    except ValueError:
        return False


def assert_inside_release(target_path, release_dir):
    root_release = (project / 'release').resolve()
    rel = Path(release_dir).resolve()
    target = Path(target_path).resolve()
    if rel != root_release and root_release not in rel.parents:
        raise ValueError('发行目录必须位于项目 release 目录内')
    if target.parent != rel:
        raise ValueError('发行目录范围无效')
    return target


def rmtree_readonly(target_path):
    def handle_readonly(func, path_str, _exc):
        try:
            os.chmod(path_str, stat.S_IWRITE | stat.S_IREAD)
        except OSError:
            pass
        func(path_str)

    if sys.version_info >= (3, 12):
        shutil.rmtree(target_path, onexc=handle_readonly)
    else:
        shutil.rmtree(target_path, onerror=handle_readonly)


def clean_stage_directory(stage_path, release_dir):
    stage_resolved = assert_inside_release(stage_path, release_dir)
    if not stage_resolved.exists():
        return
    trash = stage_resolved.with_name(f'.cleaning-{stage_resolved.name}-{uuid.uuid4().hex[:8]}')
    try:
        os.rename(stage_resolved, trash)
    except PermissionError as exc:
        raise PermissionError(
            f'旧构建目录正被占用，请先关闭正在运行的候选版套图工作台后重试：{stage_resolved}'
        ) from exc
    try:
        rmtree_readonly(trash)
    except PermissionError as exc:
        raise PermissionError(
            f'清理旧构建目录失败（文件正被占用），请先关闭正在运行的候选版套图工作台后重试：{trash}'
        ) from exc


def resolve_python_source(python_from=None):
    source = Path(python_from).resolve() if python_from else bootstrap.PORTABLE.resolve()
    if not (source / 'runtime' / 'python.exe').is_file() or not (source / 'vendor').is_dir():
        raise ValueError(f'便携 Python 目录无效，必须包含 runtime/python.exe 和 vendor/：{source}')
    return source


def validate_electron_source(source):
    source = Path(source).resolve()
    previous = source / 'resources/app/package.json'
    distribution = source.parent / 'desktop-build.json'
    if (not previous.is_file() or not distribution.is_file()
            or json.loads(previous.read_text(encoding='utf-8')).get('name') != 'yuntu-mockup-workbench'
            or json.loads(distribution.read_text(encoding='utf-8')).get('electron') != '45.1.0'
            or not (source / '套图工作台.exe').is_file()):
        raise ValueError('必须提供使用 Electron 45.1.0 的套图工作台构建目录。')
    return source


def copy_electron(source):
    source = validate_electron_source(source)
    def ignore(folder, names):
        relative = Path(folder).resolve().relative_to(source)
        return set(names).intersection({'app'}) if relative == Path('resources') else set()
    shutil.copytree(source, stage, ignore=ignore)


def cached_electron_archive():
    archive = next((Path.home()/'AppData/Local/electron/Cache').glob('*/electron-v45.1.0-win32-x64.zip'), None)
    if archive is None:
        raise FileNotFoundError('未找到缓存的 electron-v45.1.0-win32-x64.zip，请使用 --electron-from 指定兼容目录。')
    return archive


def is_tracked_source(relative_path):
    parts = relative_path.parts
    if any(part in EXCLUDED_SOURCE_DIRS for part in parts):
        return False
    if parts and parts[0] == 'native':
        return relative_path.suffix.lower() not in NATIVE_IGNORED_SUFFIXES
    return relative_path.suffix.lower() in ('.py', '.js', '.cjs', '.css', '.html', '.dll', '.pyd')


def build_portable(mcp_vendor=None, electron_from=None, python_from=None):
    release.mkdir(parents=True, exist_ok=True)
    stage_resolved = assert_inside_release(stage, release)
    python_source = resolve_python_source(python_from)
    electron_source = validate_electron_source(electron_from) if electron_from else None
    mcp_source = Path(mcp_vendor).resolve() if mcp_vendor else None
    if mcp_source:
        mcp_dependencies(mcp_source)
    else:
        mcp_dependencies(app_root / 'mcp-vendor')

    can_clean_stage = (
        stage.exists()
        and mcp_source is not None
        and not path_is_inside(mcp_source, stage_resolved)
        and not path_is_inside(python_source, stage_resolved)
        and (electron_source is None or not path_is_inside(electron_source, stage_resolved))
    )
    if stage.exists() and not can_clean_stage and electron_source is not None and electron_source != stage_resolved:
        raise ValueError(
            '目标构建目录已存在且无法整体清理，无法应用外部 --electron-from；请同时提供外部 --mcp-vendor 或先清理目标目录。'
        )

    archive = None
    if (not stage.exists() or can_clean_stage) and not electron_source:
        archive = cached_electron_archive()

    if can_clean_stage:
        print(f'Cleaning previous stage directory: {stage_resolved}', flush=True)
        clean_stage_directory(stage_resolved, release)
    elif stage.exists():
        # Preserve reusable directories inside stage while purging stale app files.
        for stale in (app_root / 'workbench', app_root / 'seed'):
            if stale.exists() and path_is_inside(stale, stage_resolved):
                rmtree_readonly(stale)
        if python_from is not None and (app_root / 'python').exists() and not path_is_inside(python_source, stage_resolved):
            rmtree_readonly(app_root / 'python')

    if not stage.exists() and electron_source:
        copy_electron(electron_source)
    if not stage.exists():
        archive = archive or cached_electron_archive()
        print('Extracting cached Electron 45.1.0...', flush=True)
        stage.mkdir()
        with zipfile.ZipFile(archive) as package:
            for entry in package.infolist():
                target = (stage / entry.filename).resolve()
                if stage.resolve() not in target.parents:
                    raise ValueError('运行环境压缩包路径无效')
            package.extractall(stage)
    app_root.mkdir(parents=True, exist_ok=True)
    for name in ('main.cjs','preload.cjs','package.json','installer_helper.py','updater.cjs','update-public-key.pem'):
        shutil.copyfile(Path(__file__).parent/name,app_root/name)
    print(f'Copying bundled Python and PSD engine from {python_source}...', flush=True)
    for name in ('runtime', 'vendor'):
        target=app_root/'python'/name
        source_dir=python_source/name
        if not target.exists() and target.resolve()!=source_dir.resolve():
            shutil.copytree(source_dir,target,ignore=shutil.ignore_patterns('__pycache__','*.pyc'))
    target = app_root / 'mcp-vendor'
    mcp_dependencies(mcp_source or target)
    if mcp_source:
        if target.exists() and target.resolve() != mcp_source.resolve():
            if target.resolve().parent != app_root.resolve() or stage.resolve() not in target.resolve().parents:
                raise ValueError('MCP 依赖构建目录范围无效')
            rmtree_readonly(target)
        if target.resolve() != mcp_source.resolve():
            shutil.copytree(mcp_source, target, ignore=shutil.ignore_patterns('__pycache__','*.pyc','bin','Scripts'))
        mcp_dependencies(target)
    server=app_root/'workbench';server.mkdir(exist_ok=True)
    for source in bootstrap.ROOT.glob('*.py'):
        if source.name not in ('acceptance.py',):
            shutil.copyfile(source,server/source.name)
    for name in ('core','web','cloud-runtime'):
        shutil.copytree(bootstrap.ROOT/name,server/name,dirs_exist_ok=True,ignore=shutil.ignore_patterns('__pycache__','*.pyc'))
    native_source = bootstrap.ROOT / 'native'
    if native_source.is_dir():
        print('Copying native runtime artifacts...', flush=True)
        shutil.copytree(native_source, server/'native', dirs_exist_ok=True, ignore=shutil.ignore_patterns(*NATIVE_IGNORE_PATTERNS))
    seed=app_root/'seed';seed.mkdir(exist_ok=True)
    # A transferable build must not reference PSDs on the build machine.
    (seed/'templates.json').write_text('[]\n',encoding='utf-8')
    shutil.copyfile(project/'使用套图工作台.md',app_root/'使用说明.md')
    shutil.copyfile(bootstrap.ROOT/'SOURCE.md',app_root/'SOURCE.md')
    icon(app_root/'app.ico')
    electron=stage/'electron.exe'
    executable=stage/'套图工作台.exe'
    if electron.exists():
        electron.rename(executable)
    wer=stage/'electron_wer.dll'
    if wer.exists():
        wer.rename(stage/'套图工作台_wer.dll')
    (stage/'请先看这里.txt').write_text('双击“套图工作台.exe”即可。无需安装Python、Photoshop或打开浏览器。\n整个文件夹需要一起保留。模板和批次设置保存在个人应用数据目录，原PSD和印花不会修改。\n',encoding='utf-8-sig')
    inventory=app_root/'install-manifest.json'
    inventory.write_text(json.dumps({'product':'yuntu-mockup-workbench','version':VERSION,'files':[
        {'path':p.relative_to(stage).as_posix(),'bytes':p.stat().st_size,'sha256':hashlib.sha256(p.read_bytes()).hexdigest()}
        for p in sorted(stage.rglob('*')) if p.is_file() and p!=inventory]},ensure_ascii=False),encoding='utf-8')
    tracked_sources = sorted(
        (p for p in bootstrap.ROOT.rglob('*') if p.is_file() and is_tracked_source(p.relative_to(bootstrap.ROOT))),
        key=lambda p: p.relative_to(bootstrap.ROOT).as_posix(),
    )
    manifest={'version':VERSION,'electron':'45.1.0','files':sum(p.is_file() for p in stage.rglob('*')),
              'bytes':sum(p.stat().st_size for p in stage.rglob('*') if p.is_file()),
              'source_sha256':{str(p.relative_to(bootstrap.ROOT)):hashlib.sha256(p.read_bytes()).hexdigest()
                  for p in tracked_sources}}
    (release/'desktop-build.json').write_text(json.dumps(manifest,ensure_ascii=False,indent=2),encoding='utf-8')
    print(json.dumps({'portable':str(executable),'bytes':manifest['bytes']}),flush=True)


def render_installer_script(stage_dir, installer_path, version):
    stage_path = Path(stage_dir)
    app_dir = stage_path / 'resources' / 'app'
    def quote(value): return str(value).replace('$', '$$').replace('"', '$\\"')
    python_helper = '"$PLUGINSDIR\\payload\\resources\\app\\python\\runtime\\python.exe" -I -X utf8 -B "$PLUGINSDIR\\payload\\resources\\app\\installer_helper.py" --payload "$PLUGINSDIR\\payload" --target "$INSTDIR" --data-root "$DataProfile" --result "$PLUGINSDIR\\update-result.ini"'
    python_release_helper = '"$PLUGINSDIR\\payload\\resources\\app\\python\\runtime\\python.exe" -I -X utf8 -B "$PLUGINSDIR\\payload\\resources\\app\\installer_helper.py" --payload "$PLUGINSDIR\\payload" --target "$INSTDIR" --data-root "$DataProfile" --result "$PLUGINSDIR\\release-result.ini" --action release-lock'
    uninstall_release_helper = '"$INSTDIR\\resources\\app\\python\\runtime\\python.exe" -I -X utf8 -B "$INSTDIR\\resources\\app\\installer_helper.py" --payload "$INSTDIR" --target "$INSTDIR" --data-root "$DataProfile" --result "$PLUGINSDIR\\uninstall-release.ini" --action release-lock'
    def safe_release_lock_steps(label):
        return [
            f'IfFileExists "$PLUGINSDIR\\payload\\resources\\app\\python\\runtime\\python.exe" 0 {label}',
            f"nsExec::ExecToLog '{python_release_helper}'",
            'Pop $0',
            f'{label}:',
        ]
    lines = [
        'Unicode true', f'Name "套图工作台 {version}"', f'OutFile "{quote(installer_path)}"',
        'InstallDir "$LOCALAPPDATA\\Programs\\YuntuMockupWorkbench"', 'RequestExecutionLevel user',
        'InstallDirRegKey HKCU "Software\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\YuntuMockupWorkbench" "UninstallString"',
        'SetCompressor zlib', '!include "MUI2.nsh"', '!include "FileFunc.nsh"',
        'AllowSkipFiles off',
        'Var ExtractOnly', 'Var NoRegister', 'Var CloseArgument', 'Var ResultMessage',
        'Var AutoRestart', 'Var DataProfile', 'Var RetryCount', 'Var CheckExtraArgs',
        'Function .onInit', '${GetParameters} $0', 'ClearErrors',
        'StrCpy $CheckExtraArgs ""',
        '${GetOptions} $0 "/EXTRACTONLY" $1', 'IfErrors normal_install',
        'StrCpy $ExtractOnly "1"', 'normal_install:', 'ClearErrors',
        '${GetOptions} $0 "/NOREGISTER" $1', 'IfErrors options_done',
        'StrCpy $NoRegister "1"', 'options_done:', 'ClearErrors',
        '${GetOptions} $0 "/AUTORESTART" $1', 'IfErrors auto_done',
        'StrCpy $AutoRestart "1"', 'StrCpy $CheckExtraArgs "--keep-lock-on-busy"', 'auto_done:',
        'StrCpy $DataProfile "$APPDATA\\套图工作台"',
        'ReadRegStr $1 HKCU "Software\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\YuntuMockupWorkbench" "DataLocation"',
        'StrCmp $1 "" profile_default', 'StrCpy $DataProfile $1', 'profile_default:',
        'ClearErrors', '${GetOptions} $0 "/PROFILE=" $1', 'IfErrors profile_done',
        'StrCpy $DataProfile $1', 'profile_done:', 'FunctionEnd',
        'Function SkipPageForAutoRestart',
        'StrCmp $AutoRestart "1" 0 skip_page_done',
        'Abort',
        'skip_page_done:',
        'FunctionEnd',
        '!define MUI_CUSTOMFUNCTION_ABORT OnUserAbortCleanup',
        'Function OnUserAbortCleanup',
        *safe_release_lock_steps('abort_release_done'),
        'FunctionEnd',
        f'!define MUI_ICON "{quote(app_dir / "app.ico")}"',
        '!define MUI_WELCOMEPAGE_TEXT "安装或更新套图工作台。已有模板、设置和批次记录会保留；更新前会备份设置。请勿在更新过程中启动软件。"',
        '!define MUI_PAGE_CUSTOMFUNCTION_PRE SkipPageForAutoRestart',
        '!insertmacro MUI_PAGE_WELCOME',
        '!define MUI_PAGE_CUSTOMFUNCTION_PRE SkipPageForAutoRestart',
        '!insertmacro MUI_PAGE_DIRECTORY',
        '!insertmacro MUI_PAGE_INSTFILES',
        '!define MUI_FINISHPAGE_RUN "$INSTDIR\\套图工作台.exe"',
        '!define MUI_PAGE_CUSTOMFUNCTION_PRE SkipPageForAutoRestart',
        '!insertmacro MUI_PAGE_FINISH',
        '!insertmacro MUI_UNPAGE_CONFIRM', '!insertmacro MUI_UNPAGE_INSTFILES',
        '!insertmacro MUI_LANGUAGE "SimpChinese"',
        'Section "安装"', 'SetShellVarContext current', 'InitPluginsDir',
        'SetOutPath "$PLUGINSDIR\\payload"', f'File /r "{quote(stage_path)}\\*"',
        'StrCmp $ExtractOnly "1" extract_only',
        'StrCmp $AutoRestart "1" 0 check_existing',
        'DetailPrint "正在更新套图工作台，请稍候…"',
        'check_existing:',
        'DetailPrint "正在检查已有版本和运行状态…"',
        f"nsExec::ExecToLog '{python_helper} --action check $CheckExtraArgs'",
        'Pop $0', 'StrCmp $0 "0" apply_update', 'StrCmp $0 "20" close_running update_failed',
        'close_running:',
        'StrCmp $AutoRestart "1" auto_wait_running',
        'IfSilent update_failed',
        'MessageBox MB_OKCANCEL|MB_ICONINFORMATION "检测到套图工作台正在运行。点击确定，将保存套图进度并关闭软件，然后继续更新。" IDOK allow_close',
        *safe_release_lock_steps('cancel_release_done'),
        'SetErrorLevel 20', 'Abort',
        'auto_wait_running:',
        'StrCpy $RetryCount 0',
        'auto_retry_check:',
        'DetailPrint "正在等待旧版套图工作台退出…"',
        'Sleep 500',
        'Delete "$PLUGINSDIR\\update-result.ini"',
        f"nsExec::ExecToLog '{python_helper} --action check --keep-lock-on-busy'",
        'Pop $0', 'StrCmp $0 "0" auto_allow_close', 'StrCmp $0 "20" 0 update_failed',
        'IntOp $RetryCount $RetryCount + 1',
        'IntCmp $RetryCount 8 auto_force_close auto_retry_check auto_force_close',
        'auto_force_close:',
        'DetailPrint "正在关闭残留的旧版套图工作台…"',
        'Delete "$PLUGINSDIR\\update-result.ini"',
        f"nsExec::ExecToLog '{python_helper} --action stop --close-running'",
        'Pop $0', 'StrCmp $0 "0" 0 update_failed',
        'Delete "$PLUGINSDIR\\update-result.ini"',
        f"nsExec::ExecToLog '{python_helper} --action check'",
        'Pop $0', 'StrCmp $0 "0" auto_allow_close update_failed',
        'auto_allow_close:',
        'StrCpy $CloseArgument "--close-running"',
        'Goto apply_update',
        'allow_close:', 'StrCpy $CloseArgument "--close-running"',
        'apply_update:', 'DetailPrint "正在备份设置并更新程序，请稍候…"',
        'Delete "$PLUGINSDIR\\update-result.ini"',
        f"nsExec::ExecToLog '{python_helper} --action install $CloseArgument'",
        'Pop $0', 'StrCmp $0 "0" register_install update_failed',
        'extract_only:',
        f"nsExec::ExecToLog '{python_helper} --action extract'",
        'Pop $0', 'StrCmp $0 "0" install_done update_failed',
        'register_install:', 'StrCmp $NoRegister "1" install_done', 'SetOutPath "$INSTDIR"',
        'WriteUninstaller "$INSTDIR\\卸载套图工作台.exe"',
        'CreateDirectory "$SMPROGRAMS\\套图工作台"',
        'CreateShortcut "$DESKTOP\\套图工作台.lnk" "$INSTDIR\\套图工作台.exe" "" "$INSTDIR\\resources\\app\\app.ico"',
        'CreateShortcut "$SMPROGRAMS\\套图工作台\\套图工作台.lnk" "$INSTDIR\\套图工作台.exe" "" "$INSTDIR\\resources\\app\\app.ico"',
        'WriteRegStr HKCU "Software\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\YuntuMockupWorkbench" "DisplayName" "套图工作台"',
        f'WriteRegStr HKCU "Software\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\YuntuMockupWorkbench" "DisplayVersion" "{version}"',
        'WriteRegStr HKCU "Software\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\YuntuMockupWorkbench" "InstallLocation" "$INSTDIR"',
        'WriteRegStr HKCU "Software\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\YuntuMockupWorkbench" "DataLocation" "$DataProfile"',
        'WriteRegStr HKCU "Software\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\YuntuMockupWorkbench" "UninstallString" \'"$INSTDIR\\卸载套图工作台.exe"\'',
        'WriteRegStr HKCU "Software\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\YuntuMockupWorkbench" "DisplayIcon" "$INSTDIR\\resources\\app\\app.ico"',
        'Goto install_done',
        'update_failed:',
        *safe_release_lock_steps('failed_release_done'),
        'ReadINIStr $ResultMessage "$PLUGINSDIR\\update-result.ini" "update" "message"',
        'StrCmp $ResultMessage "" 0 error_message_ready',
        'StrCpy $ResultMessage "安装未完成，旧版未被覆盖或恢复记录已保留。请关闭软件后重新运行安装包。"',
        'error_message_ready:', 'DetailPrint "$ResultMessage"',
        'IfSilent skip_update_error',
        'MessageBox MB_OK|MB_ICONSTOP "$ResultMessage"',
        'skip_update_error:', 'SetErrorLevel 10', 'Abort',
        'install_done:', 'StrCmp $AutoRestart "1" 0 restart_done',
        'SetAutoClose true',
        'StrCmp $ExtractOnly "1" restart_done',
        'Exec \'"$INSTDIR\\套图工作台.exe" --data-dir="$DataProfile"\'',
        'restart_done:', 'SectionEnd',
        'Section "Uninstall"', 'SetShellVarContext current',
        'InitPluginsDir', 'StrCpy $DataProfile "$APPDATA\\套图工作台"',
        'ReadRegStr $1 HKCU "Software\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\YuntuMockupWorkbench" "DataLocation"',
        'StrCmp $1 "" un_profile_default', 'StrCpy $DataProfile $1', 'un_profile_default:',
        'IfFileExists "$INSTDIR\\resources\\app\\python\\runtime\\python.exe" 0 un_remove_files',
        'DetailPrint "正在保存进度并停止后台…"',
        'nsExec::ExecToLog \'"$INSTDIR\\resources\\app\\python\\runtime\\python.exe" -I -X utf8 -B "$INSTDIR\\resources\\app\\installer_helper.py" --payload "$INSTDIR" --target "$INSTDIR" --data-root "$DataProfile" --result "$PLUGINSDIR\\uninstall-stop.ini" --action stop\'',
        'Pop $0', 'StrCmp $0 "0" un_remove_files',
        f"nsExec::ExecToLog '{uninstall_release_helper}'",
        'Pop $0',
        'IfSilent +2', 'MessageBox MB_OK|MB_ICONSTOP "套图后台仍在运行。批次和安装文件已保留。"',
        'SetErrorLevel 20', 'Abort', 'un_remove_files:',
    ]
    # Delete only installed files, never recursively remove a user-selected directory.
    for entry in sorted(stage_path.rglob('*')):
        if entry.is_file(): lines.append('Delete "$INSTDIR\\' + quote(entry.relative_to(stage_path)) + '"')
    lines.extend([
        'Delete "$INSTDIR\\卸载套图工作台.exe"',
        'Delete "$INSTDIR\\.workbench-mcp-update.json"', 'Delete "$DataProfile\\backend-update.json"',
        'Delete "$DESKTOP\\套图工作台.lnk"', 'Delete "$SMPROGRAMS\\套图工作台\\套图工作台.lnk"',
        'RMDir "$SMPROGRAMS\\套图工作台"',
        'DeleteRegKey HKCU "Software\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\YuntuMockupWorkbench"',
    ])
    for folder in sorted((p for p in stage_path.rglob('*') if p.is_dir()), key=lambda p: (-len(p.parts), p.as_posix())):
        lines.append('RMDir "$INSTDIR\\' + quote(folder.relative_to(stage_path)) + '"')
    lines.extend(['RMDir "$INSTDIR"', 'SectionEnd'])
    return '\n'.join(lines)


def build_installer():
    makensis=Path(os.environ['WORKBENCH_MAKENSIS']) if os.environ.get('WORKBENCH_MAKENSIS') else next((Path.home()/'AppData/Local/electron-builder/Cache').glob('nsis-*/nsis-*/Bin/makensis.exe'))
    installer=release/'套图工作台安装.exe'
    source=release/'installer.nsi'
    source.write_text(render_installer_script(stage, installer, VERSION), encoding='utf-8-sig')
    print('Building offline installer...',flush=True)
    subprocess.run([str(makensis),'/V2',str(source)],check=True)
    print(json.dumps({'installer':str(installer),'bytes':installer.stat().st_size}),flush=True)


if __name__=='__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('--portable-only',action='store_true')
    parser.add_argument('--candidate',action='store_true',help='Build in a separate versioned candidate directory')
    parser.add_argument('--electron-from',type=Path,help='Reuse the Electron runtime from an existing compatible distribution')
    parser.add_argument('--python-from',type=Path,help='Read-only reuse of a portable Python directory containing runtime/ and vendor/')
    parser.add_argument('--mcp-vendor',type=Path,help='Offline target populated from requirements-mcp.txt')
    args=parser.parse_args()
    if args.candidate:
        release=release/'candidates'/VERSION
        release.mkdir(parents=True,exist_ok=True)
        stage=release/('套图工作台-v'+VERSION)
        app_root=stage/'resources'/'app'
    build_portable(args.mcp_vendor, args.electron_from, args.python_from)
    if not args.portable_only:build_installer()

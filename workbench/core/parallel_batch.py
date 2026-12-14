"""Two bounded product jobs: local preparation, serialized validated publication."""
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
from contextlib import contextmanager
import csv
import hashlib
import hmac
import json
import os
import re
import sys
import threading
from pathlib import Path
import shutil
import tempfile
import time
from PIL import Image, UnidentifiedImageError
from image_export import save_image

WORKERS=2
JOURNAL='批次进度追加.jsonl'
LOCK='批次运行锁'
_ORIG_IMAGE_SAVE = Image.Image.save
_NON_IDENTITY_SETTINGS = frozenset(('engine_mode', 'performance_mode'))
_HEX_PROOF = re.compile(r'^[0-9a-f]{64}$')

class ProgressWriteError(OSError):
    pass

from artwork_sources import signature, discover, group_members, source_key, validate_roles

def sha256(path):
    digest=hashlib.sha256()
    with open(path,'rb') as stream:
        for block in iter(lambda:stream.read(1024*1024),b''): digest.update(block)
    return digest.hexdigest()

def input_snapshot(folder,extensions,limit,exclude=None,legacy=False):
    if limit<0: raise ValueError('测试数量不能为负数')
    from artwork_sources import legacy_discover
    paths=legacy_discover(folder,extensions) if legacy else discover(folder,extensions,exclude=exclude)
    rows=[(path,*signature(path)) for path in paths]
    return rows[:limit] if limit else rows

def prepare_product(renderer,source,local_dir,settings,expected_signature, *, expected_digest=None, scene_indices=None):
    """Workers only write their own local input/output cache, never the batch."""
    source=Path(source)
    from artwork_selection import for_source
    settings=for_source(settings,source)
    if expected_signature is None and source.resolve() != source.absolute():
        raise ValueError('原印花路径已变成链接，请将修复后的文件放回原位置。')
    initial = signature(source)
    if expected_signature is not None and initial != tuple(expected_signature):
        raise ValueError('原图在批次准备后发生变化，请新建批次。')
    job=Path(tempfile.mkdtemp(prefix='sku_',dir=str(local_dir)))
    try:
        local_input=job/('input'+source.suffix)
        members=group_members(source)
        if members:
            local_input=job/'input';local_input.mkdir()
            for role,path in members.items():shutil.copyfile(path,local_input/(role+path.suffix))
        else:shutil.copyfile(source,local_input)
        if expected_digest is not None and sha256(local_input) != expected_digest:
            raise ValueError(f'印花 SHA-256 已变化：{source}')
        files=[]
        target_indices = list(range(len(renderer.data['scenes']))) if scene_indices is None else list(scene_indices)
        render_iter = (renderer.render(local_input, settings) if scene_indices is None
                       else renderer.render(local_input, settings, scene_indices=target_indices))
        for scene_idx, (_, image) in zip(target_indices, render_iter):
            index = scene_idx + 1
            path=job/f'render_{index:02d}.{settings["format"]}'
            size=image.size
            try:
                def encode(target):
                    if (settings['format'] == 'png'
                            and settings.get('engine_mode', 'auto') != 'python'
                            and Image.Image.save is _ORIG_IMAGE_SAVE):
                        try:
                            import rust_engine
                            if rust_engine.is_available():
                                rust_engine.save_png_fast(image, target, dpi=settings['ppi'])
                                return
                        except Exception:
                            pass
                    save_image(image,target,settings)
                if renderer.data.get('workbench') and renderer.data['scenes'][index-1].get('fixed'):
                    # One encoded fixed page per batch, then copy it into each SKU.
                    fixed=Path(local_dir)/f'fixed_{index:02d}.{settings["format"]}'
                    with renderer._fixed_export_lock:
                        if not fixed.exists():encode(fixed)
                    shutil.copyfile(fixed,path)
                else:encode(path)
                try:
                    with Image.open(path) as check:
                        check.load()
                        if check.size!=size: raise ValueError('本地成品尺寸校验失败')
                        if settings['format']=='png' and 'A' in image.getbands() and 'A' not in check.getbands():
                            raise ValueError('本地成品透明通道校验失败')
                except UnidentifiedImageError as exc:
                    raise ValueError('刚生成的场景图片无法解码，未发布本套成品。') from exc
                files.append({'index':index,'path':path,'bytes':path.stat().st_size,'sha256':sha256(path)})
            finally: image.close()
        if len(files)!=len(target_indices): raise ValueError('生成的场景张数不完整')
        if signature(source) != initial: raise ValueError('处理期间原图发生变化，请新建批次。')
        if local_input.is_dir():
            for child in local_input.iterdir():child.unlink()
            local_input.rmdir()
        else:local_input.unlink()
        prepared = {'dir':job,'files':files,'format':settings['format']}
        if scene_indices is not None:
            prepared['partial_indices'] = set(target_indices)
        if expected_signature is None:
            prepared['repaired_input'] = list(initial)
        return prepared
    except BaseException as error:
        remove_local_job(job,Path(local_dir))
        if isinstance(error, UnidentifiedImageError):
            raise ValueError('无法识别印花的图片格式。请将原图另存为 sRGB PNG 或 JPG 后重跑。') from error
        raise

def remove_local_job(path,root):
    path=Path(path)
    if not path.exists(): return
    if path.resolve().parent!=Path(root).resolve() or not path.name.startswith('sku_'):
        raise ValueError('本地临时目录范围无效')
    shutil.rmtree(path)

def remove_upload(path,batch):
    path=Path(path)
    if not path.exists(): return
    if path.resolve().parent!=Path(batch).resolve() or not path.name.startswith('.upload_'):
        raise ValueError('上传临时目录范围无效')
    shutil.rmtree(path)

def append_record(journal,name,record):
    try:
        journal.write(json.dumps({'name':name,'record':record},ensure_ascii=False,separators=(',',':'))+'\n')
        journal.flush();os.fsync(journal.fileno())
    except OSError as error:
        raise ProgressWriteError('无法持久保存批次进度，已停止发布新结果。') from error

def copy_validated(file,target):
    digest=hashlib.sha256();size=0
    with open(file['path'],'rb') as source,open(target,'xb') as out:
        for block in iter(lambda:source.read(1024*1024),b''):
            out.write(block);digest.update(block);size+=len(block)
        out.flush()
    info = target.stat()
    if size!=file['bytes'] or digest.hexdigest()!=file['sha256'] or info.st_size!=size:
        raise ValueError('缓存或写入校验失败，未发布这一套结果。')
    file['local_id'] = [str(info.st_dev), str(info.st_ino), size, info.st_mtime_ns]

def seal_product(prepared, output, directory, source, record):
    signer = prepared.get('sign_local_product')
    if signer:
        # The stage identity survives publication. An identical pre-existing file
        # retained during a failed-only repair never acquires this ownership proof.
        record['local_ids'] = {name: file['local_id'] for name, file in zip(record['outputs'], prepared['files'])}
        record['local_proof'] = signer(output, directory, source, record)

def publish_missing(stage_file, target, file):
    """A retry can fill a missing path or reuse identical bytes, never replace an existing file."""
    if target.exists() or target.is_symlink():
        if target.is_symlink() or not target.is_file() or sha256(target) != file['sha256']:
            raise ValueError(f'已有同名成品，已保留原文件：{target.name}。请先核对该文件。')
        return
    if os.name == 'nt':
        os.rename(stage_file, target)
    else:
        os.link(stage_file, target)

def _prior_baseline(record):
    if not isinstance(record, dict):
        return None
    if record.get('status') == '成功' and record.get('outputs'):
        return record
    prior = record.get('prior_success')
    if isinstance(prior, dict) and prior.get('outputs'):
        return prior
    return None


def _file_identity_list(info):
    return [str(info.st_dev), str(info.st_ino), info.st_size, info.st_mtime_ns]


def _verified_local_ids(dest, source_name, baseline, signer):
    """Return trusted local_ids only when local_proof verifies under signer (same HMAC as batch_delete)."""
    if not isinstance(baseline, dict):
        return None
    local_ids = baseline.get('local_ids')
    if not isinstance(local_ids, dict):
        return None
    if signer is None:
        return local_ids
    proof = baseline.get('local_proof')
    if not isinstance(proof, str) or not _HEX_PROOF.fullmatch(proof):
        return None
    try:
        expected = signer(dest, dest, source_name, baseline)
        if isinstance(expected, str) and hmac.compare_digest(proof, expected):
            return local_ids
    except (KeyError, ValueError, TypeError):
        pass
    return None


def _sibling_intact(dest, target, rel, baseline, expected_hash=None, expected_size=None, *,
                    require_local_id=False, verified_ids=None):
    """Return (True, preserved_local_id_or_None) iff target is an unmodified prior output."""
    try:
        if (not target.is_file() or target.is_symlink()
                or dest.resolve() not in target.resolve().parents):
            return False, None
        info = target.stat()
    except OSError:
        return False, None
    sizes = baseline.get('sizes', {}) if baseline else {}
    hashes = baseline.get('sha256', {}) if baseline else {}
    exp_size = expected_size if expected_size is not None else sizes.get(rel)
    exp_hash = expected_hash if expected_hash is not None else hashes.get(rel)
    if exp_size is not None and info.st_size != exp_size:
        return False, None
    if not exp_hash:
        return False, None
    try:
        if sha256(target) != exp_hash:
            return False, None
    except OSError:
        return False, None
    if isinstance(verified_ids, dict) and rel in verified_ids:
        orig_id = verified_ids.get(rel)
        if not orig_id or info.st_nlink != 1 or _file_identity_list(info) != list(orig_id):
            return False, None
        return True, list(orig_id)
    if require_local_id:
        return False, None
    return True, None


def _missing_scene_indices(dest, source_name, record, expected, naming, *, require_local_id=False, signer=None):
    """Return 0-based scene indices whose outputs are missing or altered for a prior product."""
    baseline = _prior_baseline(record)
    if not baseline or len(baseline.get('outputs', ())) != expected:
        return None
    if not baseline.get('sizes') or not baseline.get('sha256'):
        return None
    verified_ids = _verified_local_ids(dest, source_name, baseline, signer)
    if require_local_id and verified_ids is None:
        return None
    missing = []
    for idx, relative in enumerate(baseline['outputs']):
        if Path(relative).is_absolute():
            missing.append(idx)
            continue
        ok, _ = _sibling_intact(
            dest, dest / relative, relative, baseline,
            require_local_id=require_local_id, verified_ids=verified_ids,
        )
        if not ok:
            missing.append(idx)
    if not missing or len(missing) == expected:
        return None
    return missing


def publish_product(prepared,dest,source_name,record_before,journal,state,safe_name,naming=None):
    """Upload a complete local set; atomically expose a new SKU directory."""
    stem=naming['folder'] if naming else safe_name(Path(source_name).stem);product=dest/stem
    relative=Path(stem)
    if relative.is_absolute() or len(relative.parts) not in (1,2) or any(safe_name(part)!=part or part in ('.','..') for part in relative.parts):
        raise ValueError('产品输出路径无效。')
    current=dest
    for part in relative.parts:
        current=current/part
        if current.is_symlink() or (hasattr(current,'is_junction') and current.is_junction()):
            raise ValueError('产品输出路径不能是链接。')
    if not product.resolve().is_relative_to(dest.resolve()):raise ValueError('产品输出路径超出批次目录。')
    product.parent.mkdir(parents=True,exist_ok=True)
    names=naming['files'] if naming else [f'{stem}_{file["index"]:02d}.{prepared["format"]}' for file in prepared['files']]
    if product.exists():
        if not product.is_dir() or product.is_symlink() or (hasattr(product,'is_junction') and product.is_junction()):
            raise ValueError('已有产品输出路径类型无效，未覆盖。')
        if not product.resolve().is_relative_to(dest.resolve()): raise ValueError('已有产品输出路径超出批次目录。')
        allowed=set(names)|{name+'.part' for name in names}
        if any(not path.is_file() or path.name not in allowed for path in product.iterdir()):
            raise ValueError('产品目录含非本批次预期的文件，未覆盖，请检查后继续。')
    baseline = _prior_baseline(record_before)
    had_prior_success = baseline is not None
    stage=Path(tempfile.mkdtemp(prefix='.upload_',dir=str(dest)))
    try:
        by_index = {file['index']: file for file in prepared['files']}
        outputs = [str(Path(stem) / name) for name in names]
        resolved_files = []
        stage_names = []
        repaired_outputs = set()
        replaceable_rels = set()
        signer = prepared.get('sign_local_product')
        require_id = bool(signer)
        verified_ids = _verified_local_ids(dest, source_name, baseline, signer) if baseline is not None else None
        for scene_idx, (name, rel) in enumerate(zip(names, outputs), 1):
            file = by_index.get(scene_idx)
            target = product / name
            if file is not None:
                if product.exists() and (target.exists() or target.is_symlink()):
                    if target.is_symlink() or not target.is_file():
                        raise ValueError(f'已有同名成品路径类型无效，已保留原文件：{name}')
                    if 'repaired_input' not in prepared or had_prior_success:
                        if verified_ids is not None and rel in verified_ids:
                            ok, preserved_id = _sibling_intact(
                                dest, target, rel, baseline,
                                expected_hash=file['sha256'], expected_size=file['bytes'],
                                require_local_id=require_id, verified_ids=verified_ids,
                            )
                            if ok:
                                resolved_files.append(dict(file, local_id=preserved_id))
                                continue
                            # Only an in-place modification on our own HMAC-verified workbench inode may be repaired;
                            # never overwrite an external replacement file and never launder its inode.
                            try:
                                cur_info = target.stat()
                                same_owned_inode = (
                                    cur_info.st_nlink == 1
                                    and _file_identity_list(cur_info)[:2] == list(verified_ids[rel])[:2]
                                )
                            except OSError:
                                same_owned_inode = False
                            if not same_owned_inode:
                                raise ValueError(f'已有同名成品身份已变化，已保留原文件：{name}')
                            replaceable_rels.add(rel)
                        elif require_id:
                            raise ValueError(f'已有未登记或证明失效的同名成品，已保留原文件：{name}')
                copy_validated(file, stage / name)
                stage_names.append((name, rel, file))
                resolved_files.append(file)
                if had_prior_success:
                    repaired_outputs.add(rel)
            else:
                ok, preserved_id = _sibling_intact(
                    dest, target, rel, baseline,
                    require_local_id=require_id, verified_ids=verified_ids,
                )
                if not ok:
                    raise ValueError(f'完好兄弟成品校验失败或身份已变化，请核对文件：{name}')
                info = target.stat()
                expected_hash = baseline['sha256'][rel]
                entry = {
                    'index': scene_idx,
                    'bytes': info.st_size,
                    'sha256': expected_hash,
                }
                if preserved_id is not None:
                    entry['local_id'] = preserved_id
                resolved_files.append(entry)
        record={'status':'成功','count':len(names),'outputs':outputs,
                'sizes':{rel:file['bytes'] for rel,file in zip(outputs,resolved_files)},
                'sha256':{rel:file['sha256'] for rel,file in zip(outputs,resolved_files)}}
        prepared_for_seal = dict(prepared, files=resolved_files)
        seal_product(prepared_for_seal, dest, dest, source_name, record)
        pending_repairs = sorted(set(record_before.get('pending_repairs', ())) | repaired_outputs)
        if pending_repairs:
            record['pending_repairs'] = pending_repairs
        if 'repaired_input' in prepared:
            record['input_signature'] = prepared['repaired_input']
        elif record_before.get('input_signature'):
            record['input_signature'] = record_before['input_signature']
        # The expected final content is durable before directory/file publication.
        # After a crash, a complete published set can be recognized on resume.
        if 'repaired_input' in prepared:
            pending = dict(record, status='失败', count=0, error='上次发布未完成，请在原批次继续重跑失败项。')
            append_record(journal, source_name, pending)
            state['records'][source_name] = pending
        else:
            append_record(journal,source_name,record)
        if not product.exists():
            os.rename(stage,product)
        elif 'repaired_input' in prepared:
            for name, rel, file in stage_names:
                if rel in replaceable_rels:
                    os.replace(stage / name, product / name)
                else:
                    publish_missing(stage / name, product / name, file)
        else:
            # Regenerate only the missing/mismatched files without touching intact siblings.
            for name, _rel, _file in stage_names:
                os.replace(stage / name, product / name)
            stage.rmdir()
        if 'repaired_input' in prepared:
            append_record(journal, source_name, record)
        state['records'][source_name]=record
        if pending_repairs:
            prepared['repaired_outputs'] = set(pending_repairs)
        return record
    finally:
        remove_upload(stage,dest)

def publish_flat_product(prepared, dest, output, source_name, previous, journal, state, names):
    """Publish shared-folder files with durable ownership for interrupted retries."""
    owned = set(previous.get('owned', []))
    if previous.get('status') == '成功':
        owned.update(previous['outputs'])
    for name in names:
        target = output / name
        if target.is_symlink() or target.exists() and not target.is_file():
            raise ValueError(f'已有同名文件，未覆盖：{name}')
        if target.is_file() and name not in owned and 'repaired_input' not in prepared:
            expected = previous.get('sha256', {}).get(name)
            if not expected or sha256(target) != expected:
                raise ValueError(f'已有同名文件，未覆盖：{name}')
            owned.add(name)
    stage = Path(tempfile.mkdtemp(prefix='.upload_', dir=dest))
    try:
        files = prepared['files']
        for file, name in zip(files, names):
            copy_validated(file, stage / name)
        record = {'status': '成功', 'count': len(names), 'outputs': names,
                  'sizes': {name: file['bytes'] for name, file in zip(names, files)},
                  'sha256': {name: file['sha256'] for name, file in zip(names, files)}}
        seal_product(prepared, output, dest, source_name, record)
        if 'repaired_input' in prepared:
            record['input_signature'] = prepared['repaired_input']
        elif previous.get('input_signature'):
            record['input_signature'] = previous['input_signature']
        pending = dict(record, status='发布中', owned=sorted(owned))
        if 'repaired_input' in prepared:
            pending.update(status='失败', count=0, error='上次发布未完成，请在原批次继续重跑失败项。')
        append_record(journal, source_name, pending)
        state['records'][source_name] = pending
        try:
            for name, file in zip(names, files):
                target = output / name
                if 'repaired_input' in prepared:
                    publish_missing(stage / name, target, file)
                elif name in owned:
                    os.replace(stage / name, target)
                elif os.name == 'nt':
                    os.rename(stage / name, target)
                else:
                    os.link(stage / name, target)
        except OSError as error:
            raise ProgressWriteError(f'发布成品时中断，可在批次记录中继续：{error}') from error
        append_record(journal, source_name, record)
        state['records'][source_name] = record
        return record
    finally:
        remove_upload(stage, dest)


@contextmanager
def batch_lock(dest, *, existing=False):
    path = dest / LOCK
    with open(path, 'r+b' if existing else 'a+b') as stream:
        stream.seek(0,os.SEEK_END)
        if existing:
            info = path.lstat()
            if (not stream.tell() or info.st_nlink != 1 or not info.st_ino or
                    getattr(info, 'st_file_attributes', 0) & 0x400 or not os.path.samestat(info, os.fstat(stream.fileno()))):
                raise ValueError('批次运行锁已改变，请重新预览')
        if not stream.tell(): stream.write(b'0');stream.flush()
        stream.seek(0)
        try:
            if os.name=='nt':
                import msvcrt
                msvcrt.locking(stream.fileno(),msvcrt.LK_NBLCK,1)
            else:
                import fcntl
                fcntl.flock(stream.fileno(),fcntl.LOCK_EX|fcntl.LOCK_NB)
        except OSError as error:
            raise ValueError('这个批次正在被另一个窗口处理，请先停止另一个窗口。') from error
        try: yield
        finally:
            stream.seek(0)
            if os.name=='nt': msvcrt.locking(stream.fileno(),msvcrt.LK_UNLCK,1)
            else: fcntl.flock(stream.fileno(),fcntl.LOCK_UN)

def replay_journal(dest,state,*,repair=True):
    path=dest/JOURNAL
    if not path.exists(): return
    with open(path,'r+b' if repair else 'rb') as stream:
        while True:
            offset=stream.tell();line=stream.readline()
            if not line: break
            if not line.endswith(b'\n'):
                if repair:
                    stream.seek(offset);stream.truncate();stream.flush();os.fsync(stream.fileno())
                break
            try:
                entry=json.loads(line)
                if not isinstance(entry['name'],str) or not isinstance(entry['record'],dict): raise ValueError()
                state['records'][entry['name']]=entry['record']
            except (ValueError,KeyError,TypeError) as error:
                raise ValueError('批次进度追加文件损坏，请保留文件并检查。') from error

def completed_record(dest,record,expected):
    if record.get('status')!='成功' or len(record.get('outputs',[]))!=expected: return False
    for relative in record['outputs']:
        path=dest/relative
        if Path(relative).is_absolute() or dest.resolve() not in path.resolve().parents: return False
        try:
            stat=path.stat()
            if not path.is_file() or (relative in record.get('sizes',{}) and stat.st_size!=record['sizes'][relative]): return False
            expected_hash=record.get('sha256',{}).get(relative)
            if expected_hash and sha256(path)!=expected_hash:return False
        except OSError: return False
    return True

def write_csv(path,files,records,root, *, explicit=False):
    temp=path.with_name(path.name+'.part')
    with open(temp,'w',encoding='utf-8-sig',newline='') as stream:
        writer=csv.writer(stream);writer.writerow(['输入文件','结果','输出张数','说明'])
        for source,_,_ in files:
            key = source.as_posix() if explicit else source_key(source,root)
            row=records.get(key)
            if row: writer.writerow([key,row['status'],row.get('count',0),row.get('error','')])
        stream.flush();os.fsync(stream.fileno())
    os.replace(temp,path)

def checkpoint(api,dest,state,files,journal=None):
    path=dest/'运行状态.json';temporary=path.with_name(path.name+'.part')
    with open(temporary,'w',encoding='utf-8') as stream:
        json.dump(state,stream,ensure_ascii=False,indent=2);stream.flush();os.fsync(stream.fileno())
    os.replace(temporary,path)
    identity = state['identity']
    write_csv(dest/'处理记录.csv',files,state['records'],identity['input'],
              explicit=identity.get('naming_schema') == 'explicit_sku_v1')
    if journal is not None:
        journal.seek(0);journal.truncate();journal.flush();os.fsync(journal.fileno())

def discover_inputs(api, source, settings, *, excluded_paths=None, excluded_dirs=None, filtered_duplicates=None):
    if 'input_layout' not in settings:
        from artwork_sources import legacy_discover
        return legacy_discover(source, api.EXTENSIONS)
    selected = settings.get('selected_artworks', []) if settings.get('export_scope') == 'selected' else []
    top_level = selected and all(Path(p).parent == source for p in selected)
    recursive = bool(settings.get('input_recursive', True)) and not top_level
    return discover(
        source,
        api.EXTENSIONS,
        exclude=settings.get('input_exclude'),
        recursive=recursive,
        excluded_paths=excluded_paths,
        exclude_junk_dirs=bool(settings.get('exclude_junk_dirs', False)),
        junk_dir_keywords=settings.get('junk_dir_keywords'),
        excluded_dirs=excluded_dirs,
        prefer_png_over_jpg=bool(settings.get('prefer_png_over_jpg', False)),
        restored_duplicates=settings.get('restored_duplicate_artworks'),
        filtered_duplicates=filtered_duplicates,
    )


def batch_inputs(api, source, settings, limit):
    from artwork_selection import select_paths
    if limit<0:raise ValueError('测试数量不能为负数')
    paths = discover_inputs(api, source, settings)
    paths = select_paths(paths, settings)
    if limit:paths=paths[:limit]
    if not paths: raise ValueError('输入文件夹中没有可处理的印花图片')
    return [(path, *signature(path)) for path in paths]


def _identity_for_compare(identity):
    cleaned = {k: v for k, v in identity.items() if k != 'files'}
    if isinstance(cleaned.get('settings'), dict):
        cleaned['settings'] = {
            k: v for k, v in cleaned['settings'].items()
            if k not in _NON_IDENTITY_SETTINGS
        }
    return cleaned


def matches_identity(saved, current, records):
    if saved == current:
        return True
    if _identity_for_compare(saved) != _identity_for_compare(current):
        return False
    original, latest = saved['files'], current['files']
    return len(original) == len(latest) and all(
        before[0] == after[0] and (before == after or records.get(before[0], {}).get('input_signature') == after[1:])
        for before, after in zip(original, latest))


def run_batch(api,manifest,input_folder,output_folder,settings,limit=0,resume=None,control=None,progress=lambda *args:None,workers=None,flat_output=None,input_files=None,on_product=None,explicit_output=None,failed_only=False,sku_mode=None):
    start=time.perf_counter()
    explicit_workers = workers is not None
    if explicit_workers and (isinstance(workers,bool) or not isinstance(workers,int) or workers < 1 or workers > 4):
        raise ValueError('并行套数只能为1或2。')
    settings=api.settings_checked(settings);control=control or api.Control()
    if failed_only and not resume:
        raise ValueError('重跑失败项需要原批次记录')
    source=Path(input_folder).resolve()
    from export_naming import plan_outputs
    template_data = json.loads(Path(manifest).read_text(encoding='utf-8'))
    if flat_output is not None:
        files, plans = flat_output['files'], flat_output['plans']
        output = flat_output['root']
        dest = Path(output_folder)
        schema = 'flat_v1'
    else:
        if failed_only and input_files is None:
            recorded = json.loads((Path(resume) / '运行状态.json').read_bytes())['identity']['files']
            files = []
            for key, size, stamp in recorded:
                path = Path(key)
                if not explicit_output and (path.is_absolute() or path.drive or '..' in path.parts):
                    raise ValueError('批次记录中的印花路径无效')
                files.append((source / path, size, stamp))
        else:
            files = input_files if input_files is not None else batch_inputs(api, source, settings, limit)
        plans = (explicit_output['plans'] if explicit_output else
                 plan_outputs(files, len(template_data['scenes']), settings, api.safe_name, source_root=source,
                              template_name=settings.get('batch_template_name', Path(manifest).stem),
                              sku_mode=sku_mode))
        output = None
        schema = 'custom_patterns_v2' if 'naming' in settings else 'source_sequence_v1'
    def input_key(path):
        return path.as_posix() if explicit_output else source_key(path, source)

    if explicit_output:
        schema = 'explicit_sku_v1'
    identity={'template_hash':hashlib.sha256(Path(manifest).read_bytes()).hexdigest(),'input':str(source),
              'settings':settings,'naming_schema':schema,
              'files':[[input_key(path),size,mtime] for path,size,mtime in files]}
    if explicit_output:
        identity.update(digests=explicit_output['digests'], output_names=plans)
    is_triptych = any(path.is_dir() for path,_,_ in files)
    if is_triptych:validate_roles(template_data)
    import rust_engine
    use_rust = (
        getattr(api, '__name__', '') == 'engine'
        and settings.get('engine_mode', 'auto') != 'python'
        and rust_engine.is_available()
        and not is_triptych
        and any(
            rust_engine.can_render_scene(template_data, sc, None, settings)
            for sc in template_data.get('scenes', ())
        )
    )
    perf_mode = settings.get('performance_mode', 'balanced')
    if explicit_workers:
        if use_rust:
            if workers not in (1, 2, 3, 4):
                raise ValueError('并行套数只能为1到4。')
        elif workers not in (1, 2):
            raise ValueError('并行套数只能为1或2。')
        effective_workers = workers
    else:
        effective_workers = (4 if perf_mode == 'turbo' else 3) if use_rust else WORKERS
    below_normal = use_rust and perf_mode != 'turbo' and sys.platform == 'win32'
    if flat_output is None:
        dest = Path(resume) if resume else api.unique_dir(output_folder,'高速套图')
    with batch_lock(dest):
        if resume:
            state=json.loads((dest/'运行状态.json').read_text(encoding='utf-8'))
            if state['identity'].get('naming_schema') not in ('source_sequence_v1','custom_patterns_v2','flat_v1','explicit_sku_v1'): raise ValueError('这个旧批次的命名规则不同，请新建批次。')
            replay_journal(dest,state)
            if not matches_identity(state['identity'], identity, state['records']):
                raise ValueError('输入文件、模板或输出设置与原批次不同，不能继续该批次')
        else: state={'identity':identity,'records':{},'template_path':str(Path(manifest).resolve())}
        work_files = ([row for row in files if state['records'].get(input_key(row[0]), {}).get('status') == '失败']
                      if failed_only else files)
        if failed_only and not work_files:
            return dest, state
        renderer=(api.Renderer(manifest, lazy_python_assets=True) if use_rust else api.Renderer(manifest))  # Fully initialized shared, read-only assets/maps.
        # Continue earlier batches with their original clipping behavior.
        state.setdefault('placement_version',1 if resume else api.PLACEMENT_VERSION)
        if state['placement_version']==1:
            renderer.allow_placement_overflow=False
        renderer._fixed_export_lock=threading.Lock()
        expected=len(renderer.data['scenes']);state['status']='运行中'
        state['batch_mode']='two_product_local_pipeline_v1'
        checkpoint(api,dest,state,files)
        progress(0,len(work_files),'','运行中',str(dest))
        completed=0;next_index=0;pending={};failed=False
        with open(dest/JOURNAL,'a+',encoding='utf-8',newline='\n') as journal, \
             open(dest/'处理记录.csv','a',encoding='utf-8-sig',newline='') as csv_stream:
            writer=csv.writer(csv_stream)
            try:
                with tempfile.TemporaryDirectory(prefix='carousel_batch_') as local,ThreadPoolExecutor(max_workers=effective_workers,thread_name_prefix='carousel',initializer=rust_engine.set_current_thread_below_normal if below_normal else None) as pool:
                    local_root=Path(local).resolve()
                    if local_root.parent!=Path(tempfile.gettempdir()).resolve() or not local_root.name.startswith('carousel_batch_'):
                        raise ValueError('本地临时目录范围无效')
                    while next_index<len(work_files) or pending:
                        while next_index<len(work_files) and len(pending)<effective_workers and not control.stop.is_set() and not control.paused.is_set():
                            path,size,mtime=work_files[next_index];next_index+=1
                            key = input_key(path)
                            old=state['records'].get(key,{})
                            if not failed_only and completed_record(output if output is not None else dest,old,expected):
                                if explicit_output:
                                    explicit_output['on_result'](key, old)
                                if on_product:
                                    pending_rep = set(old.get('pending_repairs', ()))
                                    if pending_rep:
                                        on_product(key, old, reused=True, repaired=pending_rep)
                                        cleaned = dict(old)
                                        cleaned.pop('pending_repairs', None)
                                        append_record(journal, key, cleaned)
                                        state['records'][key] = cleaned
                                    else:
                                        on_product(key, old, reused=True)
                                elif old.get('pending_repairs'):
                                    cleaned = dict(old)
                                    cleaned.pop('pending_repairs', None)
                                    append_record(journal, key, cleaned)
                                    state['records'][key] = cleaned
                                completed+=1;progress(completed,len(work_files),key,'已完成，跳过',str(dest));continue
                            digest = {'expected_digest': explicit_output['digests'][key]} if explicit_output else {}
                            expected_signature = None if failed_only else old.get('input_signature', (size, mtime))
                            signer = getattr(control, 'sign_local_product', None)
                            same_input = not failed_only or explicit_output is not None
                            if not same_input and _prior_baseline(old) is not None:
                                try:
                                    same_input = signature(path) == tuple(old.get('input_signature') or (size, mtime))
                                except OSError:
                                    same_input = False
                            missing_scenes = (None if output is not None or not same_input
                                              else _missing_scene_indices(
                                                  dest, key, old, expected, plans[key],
                                                  require_local_id=bool(signer), signer=signer,
                                              ))
                            scene_kwargs = {'scene_indices': missing_scenes} if missing_scenes is not None else {}
                            job=pool.submit(prepare_product,renderer,path,local_root,settings,expected_signature,**digest,**scene_kwargs)
                            pending[job]=(path,old)
                        if not pending:
                            if control.stop.is_set(): break
                            control.stop.wait(.1);continue
                        ready,_=wait(pending,timeout=.1,return_when=FIRST_COMPLETED)
                        # Refill the freed slot after each publication so the next
                        # local product can render while this coordinator uploads.
                        for job in list(ready)[:1]:
                            path,old=pending.pop(job);prepared=None
                            key = input_key(path)
                            try:
                                prepared=job.result()
                                prepared['sign_local_product'] = getattr(control, 'sign_local_product', None)
                                if output is not None:
                                    record = publish_flat_product(prepared, dest, output, key, old, journal, state, plans[key]['files'])
                                else:
                                    record = publish_product(prepared, dest, key, old, journal, state, api.safe_name, plans[key])
                            except ProgressWriteError: raise
                            except Exception as error:
                                record = {'status': '失败', 'count': 0, 'outputs': [], 'error': str(error)}
                                prior_base = _prior_baseline(old)
                                if prior_base is not None:
                                    record['prior_success'] = {
                                        k: prior_base[k] for k in ('outputs', 'sizes', 'sha256', 'local_ids', 'local_proof')
                                        if k in prior_base
                                    }
                                if old.get('pending_repairs'):
                                    record['pending_repairs'] = list(old['pending_repairs'])
                                if output is not None and old:
                                    record = dict(old, status='失败', count=0, error=str(error))
                                    if old['status'] == '成功':
                                        record['owned'] = old['outputs']
                                append_record(journal,key,record);state['records'][key]=record
                            finally:
                                if prepared is not None: remove_local_job(prepared['dir'],local_root)
                            repaired_outputs = (prepared.get('repaired_outputs') if prepared is not None else None) or set(record.get('pending_repairs', ()))
                            if explicit_output:
                                explicit_output['on_result'](key, record)
                            if on_product and record['status'] == '成功':
                                if repaired_outputs:
                                    on_product(key, record, repaired=repaired_outputs)
                                    if record.get('pending_repairs'):
                                        cleaned = dict(record)
                                        cleaned.pop('pending_repairs', None)
                                        append_record(journal, key, cleaned)
                                        state['records'][key] = cleaned
                                        record = cleaned
                                else:
                                    on_product(key, record)
                            elif record['status'] == '成功' and record.get('pending_repairs'):
                                cleaned = dict(record)
                                cleaned.pop('pending_repairs', None)
                                append_record(journal, key, cleaned)
                                state['records'][key] = cleaned
                                record = cleaned
                            writer.writerow([key,record['status'],record.get('count',0),record.get('error','')]);csv_stream.flush()
                            completed+=1;progress(completed,len(work_files),key,record['status'],str(dest))
            except BaseException:
                failed=True;raise
            finally:
                if hasattr(renderer, 'close'):
                    renderer.close()
                unfinished = failed_only and any(state['records'].get(input_key(row[0]), {}).get('status')
                                                 not in ('成功', '失败') for row in files)
                state['status']='处理中断' if failed else ('已停止' if control.stop.is_set() or unfinished else '已完成')
                state['last_run_seconds']=round(time.perf_counter()-start,3)
                csv_stream.flush();csv_stream.close()
                checkpoint(api,dest,state,files,journal)
        return dest,state

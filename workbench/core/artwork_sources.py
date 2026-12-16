"""Shared discovery for preview and export; a triptych folder is one product."""
from collections import OrderedDict
import copy
from dataclasses import dataclass
import hashlib
import json
import os
import re
import stat as stat_mod
import threading
import time
import uuid
from contextlib import suppress
from pathlib import Path
from PIL import Image, ImageOps, PngImagePlugin

ROLES={'left':'左','center':'中','right':'右'}
EXTENSIONS={'.png','.jpg','.jpeg','.webp','.bmp','.tif','.tiff'}
DEFAULT_JUNK_DIR_KEYWORDS=('参考','预览','备份','成品','输出','old','bak','backup','preview','ref')
JPG_DUPLICATE_EXTENSIONS=frozenset({'.jpg','.jpeg'})
DISCOVER_CACHE_TTL=20.0
DISCOVER_CACHE_MAX_ENTRIES=16
THUMB_CACHE_MAX_ITEMS=6000
THUMB_CACHE_MAX_BYTES=512*1024*1024
_HEX_THUMB_STEM=re.compile(r'^[0-9a-f]{64}$')


@dataclass(frozen=True, slots=True)
class ArtworkMeta:
    size: int
    mtime_ns: int
    resolved: str
    is_dir: bool
    rel_path: str = ''


_BasePath = type(Path())


class DiscoveredPath(_BasePath):
    """Concrete Path subclass carrying free os.scandir metadata to avoid redundant SMB RPCs."""
    __slots__ = ('_scan_meta',)

    def __new__(cls, *args, scan_meta=None):
        obj = super().__new__(cls, *args)
        obj._scan_meta = scan_meta
        return obj

    def __init__(self, *args, scan_meta=None):
        super().__init__(*args)
        self._scan_meta = scan_meta

    @property
    def scan_meta(self):
        return self._scan_meta


def get_scan_meta(path):
    return getattr(path, '_scan_meta', None)


def _is_unc_path_str(raw):
    return (isinstance(raw, str)
            and raw.startswith(('\\\\', '//'))
            and not raw.startswith(('\\\\?\\', '\\\\.\\')))


def fast_resolved_str(path):
    meta = get_scan_meta(path)
    if meta is not None and meta.resolved:
        return meta.resolved
    raw = os.fspath(path)
    if _is_unc_path_str(raw):
        return os.path.normpath(raw)
    try:
        return str(Path(raw).resolve())
    except OSError:
        return os.path.abspath(str(raw))


def fast_is_dir(path, *, extensions=None):
    meta = get_scan_meta(path)
    if meta is not None:
        return meta.is_dir
    if extensions is not None:
        _, ext = os.path.splitext(os.fspath(path))
        if ext.lower() in extensions:
            return False
    return Path(path).is_dir()


def linked(path):
    return path.is_symlink() or (hasattr(path,'is_junction') and path.is_junction())


def _group_members_scandir(folder, allow_single=False):
    found={}
    junction=getattr(os.DirEntry,'is_junction',None)
    try:
        with os.scandir(folder) as entries:
            for entry in entries:
                if entry.is_symlink() or (junction is not None and junction(entry)):
                    continue
                if not entry.is_file(follow_symlinks=False):
                    continue
                stem, ext = os.path.splitext(entry.name)
                if ext.lower() not in EXTENSIONS:
                    continue
                folded = stem.casefold()
                for role, name in ROLES.items():
                    if folded in (role, name):
                        if role in found:
                            raise ValueError(f'{folder.name}：{name}图有多个文件，请只保留一张')
                        try:
                            st = entry.stat(follow_symlinks=False)
                            meta = ArtworkMeta(st.st_size, st.st_mtime_ns, '', False, entry.name)
                            found[role] = DiscoveredPath(entry.path, scan_meta=meta)
                        except OSError:
                            found[role] = Path(entry.path)
    except OSError:
        return None
    if not found:return None
    if allow_single and len(found)==1:return None
    missing=[name for role,name in ROLES.items() if role not in found]
    if missing:raise ValueError(f'{folder.name}：缺少'+ '、'.join(missing)+'图，请补齐左、中、右')
    return found


def group_members(folder, allow_single=False):
    meta = get_scan_meta(folder)
    if meta is not None and not meta.is_dir:
        return None
    folder=Path(folder)
    if not folder.is_dir():return None
    return _group_members_scandir(folder, allow_single=allow_single)

def natural(value):
    return [int(p) if p.isdigit() else p.casefold() for p in re.split(r'(\d+)',value)]

def _match_junk_dir(dir_name, keywords):
    lowered = dir_name.casefold()
    for word in keywords:
        if word.isascii() and word.isalnum():
            if re.search(r'(?<![a-z0-9])' + re.escape(word) + r'(?![a-z0-9])', lowered):
                return word
        elif word in lowered:
            return word
    return None


def _count_dir_images(directory, extensions, junction):
    total = 0
    stack = [directory]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as entries:
                raw_entries = list(entries)
        except OSError:
            continue
        if any(e.name.casefold() == '运行状态.json' and not e.is_dir(follow_symlinks=False) for e in raw_entries):
            continue
        for entry in raw_entries:
            if entry.is_symlink() or (junction is not None and junction(entry)):
                continue
            if entry.is_dir(follow_symlinks=False):
                stack.append(Path(entry.path))
            elif os.path.splitext(entry.name)[1].lower() in extensions:
                total += 1
    return total


def filter_prefer_png(paths, *, root=None, restored_duplicates=None, filtered_duplicates=None):
    """Within the same directory, prefer .png over same-stem .jpg/.jpeg previews."""
    restored_keys = set()
    if restored_duplicates:
        for item in restored_duplicates:
            restored_keys.add(os.path.normcase(fast_resolved_str(item)))
    png_by_key = {}
    for path in paths:
        if path.suffix.lower() == '.png':
            key = (os.path.normcase(str(path.parent)), path.stem.casefold())
            png_by_key.setdefault(key, path)
    if not png_by_key:
        return list(paths)
    kept = []
    for path in paths:
        ext = path.suffix.lower()
        key = (os.path.normcase(str(path.parent)), path.stem.casefold())
        kept_png = png_by_key.get(key) if ext in JPG_DUPLICATE_EXTENSIONS else None
        if kept_png is not None:
            resolved_str = fast_resolved_str(path)
            if os.path.normcase(resolved_str) not in restored_keys:
                if filtered_duplicates is not None:
                    meta = get_scan_meta(path)
                    if meta is not None:
                        size = meta.size
                        mtime_ns = meta.mtime_ns
                    else:
                        try:
                            st = path.stat()
                            size = st.st_size
                            mtime_ns = st.st_mtime_ns
                        except OSError:
                            size = 0
                            mtime_ns = 0
                    kept_resolved_str = fast_resolved_str(kept_png)
                    filtered_duplicates.append(dict(
                        path=resolved_str,
                        rel_path=source_key(path, root) if root is not None else path.name,
                        name=path.name,
                        ext=ext,
                        size=size,
                        mtime_ns=mtime_ns,
                        kept_path=kept_resolved_str,
                        kept_rel_path=source_key(kept_png, root) if root is not None else kept_png.name,
                        kept_name=kept_png.name,
                    ))
                continue
        kept.append(path)
    return kept


def _normalize_exclude_words(exclude):
    return tuple(word.casefold() for word in (('预览','参考','preview','reference') if exclude is None else exclude) if word)


def _normalize_junk_words(exclude_junk_dirs, junk_dir_keywords):
    if not exclude_junk_dirs:
        return ()
    raw = DEFAULT_JUNK_DIR_KEYWORDS if junk_dir_keywords is None else junk_dir_keywords
    return tuple(word.strip().casefold() for word in raw if isinstance(word, str) and word.strip())


def discover(folder,extensions=EXTENSIONS,exclude=None,*,recursive=True,excluded_paths=None,
             exclude_junk_dirs=False,junk_dir_keywords=None,excluded_dirs=None,
             prefer_png_over_jpg=False,restored_duplicates=None,filtered_duplicates=None):
    root=Path(folder)
    if not str(folder).strip() or not root.is_dir():raise ValueError('请选择存在的印花文件夹')
    root_resolved=str(root.resolve())
    words=_normalize_exclude_words(exclude)
    junk_words=_normalize_junk_words(exclude_junk_dirs, junk_dir_keywords)
    roles={'左':0,'中':1,'右':2,'left':0,'center':1,'right':2}
    junction=getattr(os.DirEntry,'is_junction',None)
    ext_set=frozenset(ext.lower() for ext in extensions)
    result=[]
    def order(entry):
        stem,_=os.path.splitext(entry.name)
        role=roles.get(stem.casefold())
        return (0,role) if role is not None else (1,natural(entry.name))
    def walk(directory, resolved_dir, rel_prefix):
        with os.scandir(directory) as entries:
            raw_entries=list(entries)
        for entry in raw_entries:
            if entry.name.casefold() == '运行状态.json':
                is_state_file = (entry.is_file(follow_symlinks=True) if entry.is_symlink()
                                 else entry.is_file(follow_symlinks=False))
                if is_state_file:
                    return
        children=sorted(raw_entries,key=order)
        for entry in children:
            if entry.is_symlink() or (junction is not None and junction(entry)):continue
            child_resolved=os.path.join(resolved_dir, entry.name)
            child_rel=f'{rel_prefix}/{entry.name}' if rel_prefix else entry.name
            if entry.is_dir(follow_symlinks=False):
                if not recursive:
                    continue
                if junk_words:
                    matched=_match_junk_dir(entry.name, junk_words)
                    if matched is not None:
                        if excluded_dirs is not None:
                            # Truly prune junk directories without descending into them over SMB.
                            excluded_dirs.append(dict(
                                path=child_resolved,
                                rel_path=child_rel,
                                name=entry.name,
                                keyword=matched,
                                image_count=0,
                            ))
                        continue
                walk(Path(entry.path), child_resolved, child_rel)
                continue
            _, ext = os.path.splitext(entry.name)
            if ext.lower() not in ext_set:continue
            try:
                st = entry.stat(follow_symlinks=False)
                meta = ArtworkMeta(
                    size=st.st_size,
                    mtime_ns=st.st_mtime_ns,
                    resolved=child_resolved,
                    is_dir=False,
                    rel_path=child_rel,
                )
            except OSError:
                meta = ArtworkMeta(size=0, mtime_ns=0, resolved=child_resolved, is_dir=False, rel_path=child_rel)
            path = DiscoveredPath(entry.path, scan_meta=meta)
            if any(word in entry.name.casefold() for word in words):
                if excluded_paths is not None:excluded_paths.append(path)
            else:
                result.append(path)
    walk(root, root_resolved, '')
    if prefer_png_over_jpg:
        result = filter_prefer_png(result, root=root, restored_duplicates=restored_duplicates,
                                   filtered_duplicates=filtered_duplicates)
    return result


def _is_remote_folder(path):
    raw = os.fspath(path)
    if isinstance(raw, str) and raw.startswith(('\\\\', '//')):
        return True
    if os.name == 'nt':
        try:
            drive = Path(raw).drive
            if drive and len(drive) >= 2 and drive[1] == ':':
                import ctypes
                return ctypes.windll.kernel32.GetDriveTypeW(drive + '\\') == 4
        except Exception:
            pass
    return False


class DirectoryScanCache:
    """Short-TTL cache sharing raw os.scandir results across artworks/preflight/batch."""

    def __init__(self, ttl_seconds=DISCOVER_CACHE_TTL, max_entries=DISCOVER_CACHE_MAX_ENTRIES):
        self.ttl_seconds = float(ttl_seconds)
        self.max_entries = max(1, int(max_entries))
        self._lock = threading.Lock()
        self._entries = OrderedDict()
        self._seq = 0
        self._global_invalidate_gen = 0
        self._generations = OrderedDict()
        self._folder_invalidate_gen = OrderedDict()

    def _trim_tracking(self):
        cap = max(64, self.max_entries * 8)
        while len(self._generations) > cap:
            self._generations.popitem(last=False)
        while len(self._folder_invalidate_gen) > cap:
            self._folder_invalidate_gen.popitem(last=False)

    def invalidate(self, folder=None):
        with self._lock:
            self._seq += 1
            if folder is None:
                self._global_invalidate_gen = self._seq
                self._entries.clear()
                self._generations.clear()
                self._folder_invalidate_gen.clear()
                return
            prefix = os.path.normcase(fast_resolved_str(folder))
            self._folder_invalidate_gen[prefix] = self._seq
            self._folder_invalidate_gen.move_to_end(prefix)
            for key in [k for k in self._entries if k[0] == prefix]:
                self._entries.pop(key, None)
            for key in [k for k in self._generations if k[0] == prefix]:
                self._generations[key] = self._seq
                self._generations.move_to_end(key)
            self._trim_tracking()

    def get_or_scan(self, folder, extensions=EXTENSIONS, exclude=None, *, recursive=True,
                    excluded_paths=None, exclude_junk_dirs=False, junk_dir_keywords=None,
                    excluded_dirs=None, prefer_png_over_jpg=False, restored_duplicates=None,
                    filtered_duplicates=None, refresh=False):
        if not str(folder).strip():
            raise ValueError('请选择存在的印花文件夹')
        root = Path(folder)
        norm_root = os.path.normcase(fast_resolved_str(root))
        ext_key = frozenset(ext.lower() for ext in extensions)
        words = _normalize_exclude_words(exclude)
        junk_words = _normalize_junk_words(exclude_junk_dirs, junk_dir_keywords)
        cache_key = (norm_root, ext_key, words, bool(recursive), junk_words)
        is_remote = _is_remote_folder(root)

        now = time.monotonic()
        cached = None
        if not refresh and self.ttl_seconds > 0:
            with self._lock:
                entry = self._entries.get(cache_key)
                if entry is not None:
                    if now - entry['scanned_at'] <= self.ttl_seconds:
                        self._entries.move_to_end(cache_key)
                        cached = entry
                    else:
                        self._entries.pop(cache_key, None)
            if cached is not None and not is_remote and cached.get('root_mtime_ns') is not None:
                try:
                    if os.stat(root).st_mtime_ns != cached['root_mtime_ns']:
                        cached = None
                        with self._lock:
                            self._entries.pop(cache_key, None)
                except OSError:
                    cached = None

        if cached is not None:
            raw_files = list(cached['files'])
            raw_excluded = cached['excluded_paths']
            raw_excluded_dirs = cached['excluded_dirs']
            from_cache = True
        else:
            # Allocate a monotonic scan generation before scanning so a slow stale scan
            # can never overwrite a newer refresh=true scan or invalidate() call.
            with self._lock:
                self._seq += 1
                my_gen = self._seq
                self._generations[cache_key] = my_gen
                self._generations.move_to_end(cache_key)
                if refresh:
                    self._entries.pop(cache_key, None)
                self._trim_tracking()
            root_mtime_ns = None
            if not is_remote:
                try:
                    root_mtime_ns = os.stat(root).st_mtime_ns
                except OSError:
                    root_mtime_ns = None
            raw_excluded = []
            raw_excluded_dirs = []
            raw_files = discover(
                root, extensions, exclude=exclude, recursive=recursive,
                excluded_paths=raw_excluded,
                exclude_junk_dirs=exclude_junk_dirs,
                junk_dir_keywords=junk_dir_keywords,
                excluded_dirs=raw_excluded_dirs,
                prefer_png_over_jpg=False,
            )
            if self.ttl_seconds > 0:
                with self._lock:
                    current_key_gen = self._generations.get(cache_key)
                    min_valid_gen = max(
                        self._global_invalidate_gen,
                        self._folder_invalidate_gen.get(norm_root, 0),
                    )
                    # Only allow write-back when this key is still tracked at the exact same
                    # generation (eviction after 128+ other scans or any refresh/invalidate drops it).
                    if current_key_gen == my_gen and my_gen >= min_valid_gen:
                        self._entries[cache_key] = {
                            'scanned_at': time.monotonic(),
                            'root_mtime_ns': root_mtime_ns,
                            'generation': my_gen,
                            'files': tuple(raw_files),
                            'excluded_paths': tuple(raw_excluded),
                            'excluded_dirs': tuple(copy.deepcopy(raw_excluded_dirs)),
                        }
                        self._entries.move_to_end(cache_key)
                        while len(self._entries) > self.max_entries:
                            self._entries.popitem(last=False)
            from_cache = False

        if excluded_paths is not None:
            excluded_paths.extend(raw_excluded)
        if excluded_dirs is not None:
            excluded_dirs.extend(copy.deepcopy(raw_excluded_dirs))
        if prefer_png_over_jpg:
            result = filter_prefer_png(
                raw_files, root=root,
                restored_duplicates=restored_duplicates,
                filtered_duplicates=filtered_duplicates,
            )
        else:
            result = list(raw_files)
        return result, from_cache


def discover_cached(scan_cache, folder, extensions=EXTENSIONS, exclude=None, *, recursive=True,
                    excluded_paths=None, exclude_junk_dirs=False, junk_dir_keywords=None,
                    excluded_dirs=None, prefer_png_over_jpg=False, restored_duplicates=None,
                    filtered_duplicates=None, refresh=False, return_hit=False):
    if scan_cache is None:
        result = discover(
            folder, extensions, exclude=exclude, recursive=recursive,
            excluded_paths=excluded_paths, exclude_junk_dirs=exclude_junk_dirs,
            junk_dir_keywords=junk_dir_keywords, excluded_dirs=excluded_dirs,
            prefer_png_over_jpg=prefer_png_over_jpg, restored_duplicates=restored_duplicates,
            filtered_duplicates=filtered_duplicates,
        )
        return (result, False) if return_hit else result
    result, from_cache = scan_cache.get_or_scan(
        folder, extensions, exclude=exclude, recursive=recursive,
        excluded_paths=excluded_paths, exclude_junk_dirs=exclude_junk_dirs,
        junk_dir_keywords=junk_dir_keywords, excluded_dirs=excluded_dirs,
        prefer_png_over_jpg=prefer_png_over_jpg, restored_duplicates=restored_duplicates,
        filtered_duplicates=filtered_duplicates, refresh=refresh,
    )
    return (result, from_cache) if return_hit else result


def legacy_discover(folder,extensions=EXTENSIONS):
    """Keep pre-0.3.5 batch identities stable when resuming saved settings."""
    root=Path(folder);result=[];single=[];groups=[]
    def walk(directory):
        if (directory/'运行状态.json').is_file():return
        members=group_members(directory,allow_single=True)
        if members:
            groups.append(directory);result.extend(members[r] for r in ROLES);return
        children=sorted(directory.iterdir(),key=lambda p:natural(p.name))
        if any(p.is_file() and p.suffix.lower() in EXTENSIONS and p.stem.casefold() in (*ROLES,*ROLES.values()) for p in children):single.append(directory)
        for path in children:
            if linked(path):continue
            if path.is_dir():walk(path)
            elif path.suffix.lower() in extensions:result.append(path)
    walk(root)
    if groups:
        for directory in single:group_members(directory)
    return result

def fast_relative_posix(path, root):
    """Compute POSIX relative path using scan metadata without pathlib.relative_to() overhead."""
    meta = get_scan_meta(path)
    if meta is not None and meta.resolved:
        r_raw = os.fspath(root)
        if os.path.isabs(r_raw):
            r_norm = os.path.normpath(r_raw).rstrip('\\/')
            m_str = meta.resolved
            r_len = len(r_norm)
            if len(m_str) > r_len and m_str[r_len] in ('\\', '/'):
                if os.path.normcase(m_str[:r_len]) == os.path.normcase(r_norm):
                    return m_str[r_len + 1:].replace('\\', '/')
    return Path(path).relative_to(root).as_posix()


def source_key(path,root):
    relative=fast_relative_posix(path,root)
    return Path(path).name if relative=='.' else relative


def stat_signature(path):
    """Fresh filesystem signature using a single stat() for regular files; returns ((size, mtime_ns), is_dir)."""
    target = Path(path)
    st = target.stat()
    if stat_mod.S_ISDIR(st.st_mode):
        members = _group_members_scandir(target)
        if members:
            rows = []
            for role, member in sorted(members.items()):
                meta = get_scan_meta(member)
                if meta is not None:
                    rows.append((role, member.name, meta.size, meta.mtime_ns))
                else:
                    mst = member.stat()
                    rows.append((role, member.name, mst.st_size, mst.st_mtime_ns))
            sig = (sum(r[2] for r in rows), int.from_bytes(hashlib.sha256(json.dumps(rows).encode()).digest()[:8], 'big'))
            return sig, True
        return (st.st_size, st.st_mtime_ns), True
    return (st.st_size, st.st_mtime_ns), False


def signature(path):
    sig, _ = stat_signature(path)
    return sig


def fast_signature(path):
    """Use free scandir metadata when available; fall back to a fresh single-stat signature."""
    meta = get_scan_meta(path)
    if meta is not None and not meta.is_dir:
        return (meta.size, meta.mtime_ns)
    return signature(path)


def thumbnail_cache_key(resolved, sig):
    return hashlib.sha256(('artwork-thumbnail-v2:' + str(resolved) + repr(sig)).encode('utf-8')).hexdigest()


def peek_cached_thumbnail(target, *, touch_interval=300.0):
    """Validate an already-generated local PNG thumbnail without touching the source artwork."""
    target = Path(target)
    try:
        st = target.stat()
        with Image.open(target, formats=('PNG',)) as image:
            width, height, has_alpha = json.loads(image.info['workbench-original'])
            if type(width) is not int or type(height) is not int or min(width, height) < 1 or type(has_alpha) is not bool:
                raise ValueError('缩略图缺少有效的原图信息')
            image.verify()
    except (OSError, KeyError, ValueError, TypeError, SyntaxError):
        return None
    if touch_interval is None or (time.time() - st.st_mtime) >= touch_interval:
        with suppress(OSError):
            os.utime(target, None)
    return width, height, has_alpha


def thumbnail(path):
    members = None if (get_scan_meta(path) is not None and not get_scan_meta(path).is_dir) else group_members(path)
    if not members:
        with Image.open(path) as raw:
            exif = raw.getexif()
            orient = exif.get(274, 1) if exif else 1
            orig_size = (raw.height, raw.width) if orient in (5, 6, 7, 8) else raw.size
            if raw.format == 'JPEG' and max(raw.size) > 440:
                raw.draft('RGB', (440, 440))
            transposed = ImageOps.exif_transpose(raw)
            has_transparency = 'A' in transposed.getbands() or 'transparency' in transposed.info
            if has_transparency:
                out = transposed.copy() if transposed.mode == 'RGBA' and transposed is raw else (
                    transposed if transposed.mode == 'RGBA' else transposed.convert('RGBA')
                )
            else:
                out = transposed.copy() if transposed.mode == 'RGB' and transposed is raw else (
                    transposed if transposed.mode == 'RGB' else transposed.convert('RGB')
                )
            out.info['_workbench_original_size'] = orig_size
            return out
    result=Image.new('RGBA',(330,150),'#f3f8fe')
    for i,role in enumerate(ROLES):
        with Image.open(members[role]) as raw:
            im=ImageOps.exif_transpose(raw).convert('RGBA');im.thumbnail((106,150))
            result.paste(im,(i*110+(106-im.width)//2,(150-im.height)//2),im);im.close()
    return result


def cached_thumbnail(path, cache, resolved, *, sig=None):
    sig_val = fast_signature(path) if sig is None else sig
    key = thumbnail_cache_key(resolved, sig_val)
    target = Path(cache) / (key + '.png')
    hit = peek_cached_thumbnail(target, touch_interval=0.0)
    if hit is not None:
        width, height, has_alpha = hit
        return target, width, height, has_alpha
    with thumbnail(path) as image:
        orig_size = image.info.get('_workbench_original_size') or image.size
        width, height = int(orig_size[0]), int(orig_size[1])
        has_alpha = 'A' in image.getbands() and image.getchannel('A').getextrema()[0] < 255
        image.thumbnail((220, 220))
        metadata = PngImagePlugin.PngInfo()
        metadata.add_text('workbench-original', json.dumps([width, height, has_alpha]))
        temporary = target.with_suffix('.' + uuid.uuid4().hex + '.part')
        try:
            image.save(temporary, format='PNG', pnginfo=metadata)
            temporary.replace(target)
        finally:
            temporary.unlink(missing_ok=True)
    return target, width, height, has_alpha


def prune_thumbnail_cache(cache_dir, *, max_items=THUMB_CACHE_MAX_ITEMS, max_bytes=THUMB_CACHE_MAX_BYTES):
    """LRU-prune artwork thumbnails using a single os.scandir pass (bounded by count and total bytes)."""
    cache_dir = Path(cache_dir)
    if not cache_dir.is_dir():
        return 0
    entries = []
    total_bytes = 0
    try:
        with os.scandir(cache_dir) as it:
            for entry in it:
                name = entry.name
                if len(name) != 68 or not name.endswith('.png') or entry.is_symlink():
                    continue
                if not _HEX_THUMB_STEM.fullmatch(name[:-4]):
                    continue
                try:
                    st = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                entries.append((st.st_mtime_ns, st.st_size, entry.path))
                total_bytes += st.st_size
    except OSError:
        return 0
    if len(entries) <= max_items and total_bytes <= max_bytes:
        return 0
    entries.sort(key=lambda item: item[0], reverse=True)
    kept_bytes = 0
    removed = 0
    for idx, (_mtime, size, full_path) in enumerate(entries):
        if idx < max_items and kept_bytes + size <= max_bytes:
            kept_bytes += size
            continue
        try:
            os.unlink(full_path)
            removed += 1
        except OSError:
            pass
    return removed


def slots(ops):
    for op in ops:
        if op['kind']=='slot':yield op
        yield from slots(op.get('ops',[]))
        if op.get('base_op'):yield from slots([op['base_op']])

def validate_roles(data):
    active=[op for scene in data['scenes'] if not scene.get('fixed') for op in slots(scene['ops'])]
    if not active:return
    if any(op.get('artwork_role') not in ROLES for op in active):
        raise ValueError('三联画需要先在模板的印花图层设置左、中、右对应关系，再保存场景设置')
    missing=set(ROLES)-{op['artwork_role'] for op in active}
    if missing:raise ValueError('模板缺少对应印区：'+'、'.join(ROLES[r] for r in ROLES if r in missing))

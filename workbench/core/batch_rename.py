"""Batch file renaming engine, collision guard, preview planner, and lossless atomic copy."""
import hashlib
import os
import re
import uuid
from pathlib import Path
from string import Formatter

_INVALID_CHARS_RE = re.compile(r'[\\/:*?"<>|\x00-\x1f]+')
_RESERVED_DEVICE_RE = re.compile(r'^(CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\.|$)', re.I)
_SEQ_TAIL_RE = re.compile(r'^(.*?)(\d+)$')

DEFAULT_RENAME = {
    'mode': 'keep',            # 'keep' | 'sequence' | 'template'
    'sequence_start': '',      # e.g. 'HUWE-ZQ-JIT-00001'
    'template': '{name}',      # supports {name}, {index}, {index:04}, {width}, {height}
    'prefix': '',
    'suffix': '',
    'replace_rules': '',       # multi-line: 'old=>new' or 'old->new' or 'text_to_delete'
    'case_mode': 'keep',       # 'keep' | 'upper' | 'lower'
    'conflict_policy': 'dedupe',  # 'dedupe' | 'error'
}

_ALLOWED_TEMPLATE_FIELDS = frozenset(('name', 'index', 'width', 'height'))


def checked_rename_config(raw, *, require_valid_sequence=False):
    if raw is None:
        return dict(DEFAULT_RENAME)
    if not isinstance(raw, dict):
        raise ValueError('批量改命名设置无效')
    cfg = dict(DEFAULT_RENAME)
    for key in cfg:
        if key in raw and raw[key] is not None:
            cfg[key] = str(raw[key])
    if cfg['mode'] not in ('keep', 'sequence', 'template'):
        raise ValueError('命名基础模式无效')
    if cfg['case_mode'] not in ('keep', 'upper', 'lower'):
        raise ValueError('大小写转换模式无效')
    if cfg['conflict_policy'] not in ('dedupe', 'error'):
        raise ValueError('重名处理策略无效')
    if len(cfg['prefix']) > 80 or len(cfg['suffix']) > 80:
        raise ValueError('前缀或后缀长度不能超过 80 个字符')
    if len(cfg['sequence_start']) > 120:
        raise ValueError('起始名称长度不能超过 120 个字符')
    if len(cfg['replace_rules']) > 4000:
        raise ValueError('查找替换规则过长')
    if cfg['mode'] == 'template':
        tpl = cfg['template'].strip()
        if not tpl or len(tpl) > 150:
            raise ValueError('命名模板不能为空且不能超过 150 个字符')
        try:
            for _, field, spec, conversion in Formatter().parse(tpl):
                if field is None:
                    continue
                if field not in _ALLOWED_TEMPLATE_FIELDS or conversion:
                    raise ValueError(f'不支持的命名变量：{{{field}}}')
                if spec:
                    if field != 'index' or not re.fullmatch(r'0[1-6]d?', spec):
                        raise ValueError('补零格式仅支持如 {index:04}')
            tpl.format(name='sample', index=1, width=1000, height=1000)
        except (ValueError, KeyError, IndexError) as exc:
            raise ValueError('命名模板无效：' + str(exc)) from exc
        cfg['template'] = tpl
    if cfg['mode'] == 'sequence':
        seq = cfg['sequence_start'].strip()
        cfg['sequence_start'] = seq
        if seq:
            if not _SEQ_TAIL_RE.match(seq):
                raise ValueError('起始名称必须以数字结尾，例如 HUWE-ZQ-JIT-00001')
        elif require_valid_sequence:
            raise ValueError('请输入起始名称（必须以数字结尾，例如 HUWE-ZQ-JIT-00001）')
    return cfg


def parse_sequence_start(value):
    text = str(value or '').strip()
    match = _SEQ_TAIL_RE.match(text)
    if not match:
        raise ValueError('起始名称必须以数字结尾，例如 HUWE-ZQ-JIT-00001')
    prefix, digits = match.group(1), match.group(2)
    return prefix, int(digits), len(digits)


def parse_replace_rules(text):
    rules = []
    if not text:
        return rules
    for raw_line in str(text).splitlines():
        line = raw_line.strip('\r\n')
        if not line:
            continue
        if '=>' in line:
            old, new = line.split('=>', 1)
        elif '->' in line:
            old, new = line.split('->', 1)
        else:
            old, new = line, ''
        if old:
            rules.append((old, new))
    return rules


def sanitize_stem(stem, fallback='image', *, max_len=100, ext_len=4):
    """Clean Windows illegal characters, reserved names, and excessive length.

    Returns (clean_stem, warnings_list).
    """
    warnings = []
    cleaned = _INVALID_CHARS_RE.sub('_', str(stem or ''))
    if cleaned != str(stem or ''):
        warnings.append('已过滤文件名中的非法字符')
    cleaned = cleaned.strip(' .')
    if not cleaned:
        cleaned = fallback
        warnings.append('文件名清洗后为空，已回退为默认名称')
    if _RESERVED_DEVICE_RE.match(cleaned):
        head, dot, tail = cleaned.partition('.')
        cleaned = f'{head}_file{dot}{tail}' if dot else f'{cleaned}_file'
        warnings.append('命中 Windows 保留文件名，已自动追加 _file')
    limit = max(12, max_len - ext_len)
    if len(cleaned) > limit:
        digest = '_' + hashlib.sha256(cleaned.encode('utf-8')).hexdigest()[:6]
        keep = max(4, limit - len(digest))
        head = cleaned[:keep].rstrip(' .') or cleaned[:keep]
        cleaned = head + digest
        warnings.append('文件名过长，已安全截断并附校验后缀')
    return cleaned, warnings


def _format_extension(fmt, source_path, *, needs_alpha=False, is_lossless=False):
    ext = Path(source_path).suffix.lower()
    if is_lossless:
        return ext or '.png'
    if fmt == 'keep':
        if needs_alpha and ext in ('.jpg', '.jpeg', '.bmp'):
            return '.png'
        if ext in ('.png', '.jpg', '.jpeg', '.webp'):
            return ext
        return '.png'
    return '.' + fmt


def _apply_rename_stem(source_path, index, cfg, rules, *, width=0, height=0, seq_info=None):
    orig_stem = Path(source_path).stem
    mode = cfg['mode']
    if mode == 'sequence' and seq_info is not None:
        seq_prefix, seq_start, pad_width = seq_info
        stem = f'{seq_prefix}{seq_start + index:0{pad_width}d}'
    elif mode == 'template':
        stem = cfg['template'].format(
            name=orig_stem,
            index=index + 1,
            width=width or 0,
            height=height or 0,
        )
    else:
        stem = orig_stem
    for old, new in rules:
        stem = stem.replace(old, new)
    stem = f"{cfg['prefix']}{stem}{cfg['suffix']}"
    if cfg['case_mode'] == 'upper':
        stem = stem.upper()
    elif cfg['case_mode'] == 'lower':
        stem = stem.lower()
    return stem


def _dedupe_stem(stem, counter, *, max_len=100, ext_len=4):
    tail = f'_{counter}'
    limit = max(8, max_len - ext_len - len(tail))
    head = stem[:limit].rstrip(' .') or stem[:limit]
    return head + tail


def plan_batch_rename(files, source_root, settings, *, dimensions_map=None, split_counts=None, formats_map=None, strict_raise=False):
    """Plan deterministic output paths for flat or preserve_tree layouts.

    Parameters
    ----------
    files : list[Path | tuple]
        List of Path objects or (Path, size, mtime) tuples.
    source_root : Path | str
        Root input directory (or parent directory for single-file preview).
    settings : dict
        Checked artwork_adjust settings.
    dimensions_map : dict[str, tuple[int, int]] | None
        Optional map of resolved path str -> (width, height) for {width}/{height} tokens.
    split_counts : dict[str, int] | None
        Optional map of resolved path str -> output image count (e.g. 3 for triptych).
    strict_raise : bool
        When True and conflict_policy == 'error' and conflicts exist, raises ValueError.
    """
    from artwork_sources import source_key
    import artwork_adjust

    source_root = Path(source_root).resolve()
    enable_rename = bool(settings.get('enable_rename', False))
    cfg = checked_rename_config(
        settings.get('rename') if enable_rename else DEFAULT_RENAME,
        require_valid_sequence=enable_rename and settings.get('rename', {}).get('mode') == 'sequence',
    )
    seq_info = None
    if enable_rename and cfg['mode'] == 'sequence' and cfg['sequence_start']:
        seq_info = parse_sequence_start(cfg['sequence_start'])
    rules = parse_replace_rules(cfg['replace_rules']) if enable_rename else []

    layout = settings.get('output_layout', 'flat')
    enable_crop = bool(settings.get('enable_crop', True))
    enable_resize = bool(settings.get('enable_resize', True))
    crop_mode = settings.get('crop_mode', 'none') if enable_crop else 'none'
    trim = settings.get('trim', 'none') if enable_crop else 'none'
    padding = int(settings.get('padding', 0) or 0) if enable_crop else 0
    fmt = settings.get('format', 'png') if enable_resize else 'keep'
    size_mode = settings.get('size_mode', 'original') if enable_resize else 'original'
    fit_mode = settings.get('fit', 'contain')
    artwork_scale = int(settings.get('artwork_scale', 100) or 100)
    needs_alpha = (
        crop_mode == 'circle'
        or trim in ('cutout', 'black_cutout')
        or padding > 0
        or (enable_resize and size_mode == 'artwork_scale' and artwork_scale < 100)
    )
    is_lossless = artwork_adjust.is_lossless_rename_only(settings)

    dims = dimensions_map or {}
    splits = split_counts or {}
    fmts = formats_map or {}

    # Pass 1: build intended target paths per input file (expanding split outputs).
    raw_entries = []
    reserved = set()
    for idx, row in enumerate(files):
        path = Path(row[0] if isinstance(row, (tuple, list)) else row)
        resolved_str = str(path.resolve())
        try:
            rel_path = source_key(path, source_root)
        except ValueError:
            rel_path = path.name
        rel_dir = ''
        if layout == 'preserve_tree':
            rel_parent = Path(rel_path).parent
            if str(rel_parent) not in ('', '.'):
                rel_dir = rel_parent.as_posix()

        w, h = dims.get(resolved_str, (0, 0))
        if resolved_str in fmts:
            ext = fmts[resolved_str]
            if not ext.startswith('.'):
                ext = '.' + ext
        else:
            ext = _format_extension(fmt, path, needs_alpha=needs_alpha, is_lossless=is_lossless)
        if enable_rename:
            raw_stem = _apply_rename_stem(path, idx, cfg, rules, width=w, height=h, seq_info=seq_info)
        else:
            raw_stem = path.stem

        clean_stem, stem_warnings = sanitize_stem(raw_stem, fallback=f'image_{idx + 1}', ext_len=len(ext) + 4)
        if layout == 'legacy_folder':
            rel_dir = clean_stem

        count = int(splits.get(resolved_str, 0) or 0)
        if count <= 0:
            if crop_mode == 'triptych':
                count = 3
            else:
                count = 1

        # Build intended per-split candidate names
        candidates = []
        if count > 1:
            pad_w = max(2, len(str(count)))
            for part_idx in range(1, count + 1):
                part_stem = f'{clean_stem}-{part_idx:0{pad_w}d}'
                part_stem, part_warns = sanitize_stem(part_stem, fallback=f'image_{idx + 1}-{part_idx:02d}', ext_len=len(ext))
                fname = part_stem + ext
                rel_out = f'{rel_dir}/{fname}' if rel_dir else fname
                candidates.append((part_stem, ext, rel_dir, rel_out, list(dict.fromkeys(stem_warnings + part_warns))))
                reserved.add(rel_out.casefold())
        else:
            fname = clean_stem + ext
            rel_out = f'{rel_dir}/{fname}' if rel_dir else fname
            candidates.append((clean_stem, ext, rel_dir, rel_out, list(stem_warnings)))
            reserved.add(rel_out.casefold())

        raw_entries.append({
            'index': idx,
            'path': path,
            'source': resolved_str,
            'rel_path': rel_path,
            'original_name': path.name,
            'candidates': candidates,
        })

    # Pass 2: collision resolution / strict conflict detection.
    assigned = {}  # folded_rel_out -> first entry source rel_path
    dedupe_cursors = {}
    items = []
    conflicts = []
    dedupe_count = 0
    warning_count = 0
    total_outputs = 0

    for entry in raw_entries:
        resolved_outputs = []
        entry_warnings = []
        entry_status = 'ok'
        for base_stem, ext, rel_dir, intended_rel, cand_warns in entry['candidates']:
            entry_warnings.extend(cand_warns)
            folded = intended_rel.casefold()
            if folded not in assigned:
                assigned[folded] = entry['rel_path']
                final_rel = intended_rel
            else:
                first_owner = assigned[folded]
                if cfg['conflict_policy'] == 'error':
                    entry_status = 'conflict'
                    final_rel = intended_rel
                    conflicts.append({
                        'target': intended_rel,
                        'first': first_owner,
                        'duplicate': entry['rel_path'],
                    })
                    entry_warnings.append(f'与 {first_owner} 目标文件名重名：{intended_rel}')
                else:
                    cursor_key = (rel_dir.casefold(), base_stem.casefold(), ext.casefold())
                    n = dedupe_cursors.get(cursor_key, 2)
                    chosen = None
                    for _ in range(len(raw_entries) * 4 + 1000):
                        cand_stem = _dedupe_stem(base_stem, n, ext_len=len(ext))
                        cand_fname = cand_stem + ext
                        cand_rel = f'{rel_dir}/{cand_fname}' if rel_dir else cand_fname
                        n += 1
                        if cand_rel.casefold() not in reserved and cand_rel.casefold() not in assigned:
                            chosen = cand_rel
                            break
                    dedupe_cursors[cursor_key] = n
                    if chosen is None:
                        tag = hashlib.sha256(f'{entry["rel_path"]}:{len(assigned)}'.encode('utf-8')).hexdigest()[:6]
                        cand_fname = _dedupe_stem(base_stem, tag, ext_len=len(ext)) + ext
                        chosen = f'{rel_dir}/{cand_fname}' if rel_dir else cand_fname
                    assigned[chosen.casefold()] = entry['rel_path']
                    final_rel = chosen
                    if entry_status != 'conflict':
                        entry_status = 'deduped'
                    dedupe_count += 1
                    entry_warnings.append(f'重名已自动调整为 {Path(final_rel).name}')
            resolved_outputs.append(final_rel)
            total_outputs += 1

        entry_warnings = list(dict.fromkeys(entry_warnings))
        if entry_status == 'ok' and entry_warnings:
            entry_status = 'warning'
        if entry_warnings:
            warning_count += 1
        items.append({
            'index': entry['index'] + 1,
            'source': entry['source'],
            'rel_path': entry['rel_path'],
            'original_name': entry['original_name'],
            'outputs': resolved_outputs,
            'new_name': resolved_outputs[0] if len(resolved_outputs) == 1 else f'{resolved_outputs[0]} 等 {len(resolved_outputs)} 张',
            'status': entry_status,
            'warnings': entry_warnings,
        })

    if strict_raise and conflicts:
        samples = '；'.join(f'{c["target"]}（{c["first"]} / {c["duplicate"]}）' for c in conflicts[:3])
        extra = f' 等共 {len(conflicts)} 处冲突' if len(conflicts) > 3 else ''
        raise ValueError(f'批量改命名存在重名冲突：{samples}{extra}。请修改命名规则或开启“重名自动补后缀”。')

    return {
        'total_inputs': len(raw_entries),
        'total_outputs': total_outputs,
        'conflict_count': len(conflicts),
        'dedupe_count': dedupe_count,
        'warning_count': warning_count,
        'conflicts': conflicts[:100],
        'is_lossless_copy': is_lossless,
        'items': items,
    }


def copy_file_atomic(src, dst):
    """Lossless byte-for-byte copy via temp file + fsync + os.replace. Never decodes pixels."""
    src_path = Path(src).resolve()
    dst_path = Path(dst).resolve()
    if src_path == dst_path:
        raise ValueError('禁止覆盖原始图片文件')
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = dst_path.with_name(f'.{dst_path.name}.{uuid.uuid4().hex[:8]}.part')
    digest = hashlib.sha256()
    total_size = 0
    try:
        with open(src_path, 'rb') as fin, open(tmp_path, 'wb') as fout:
            for chunk in iter(lambda: fin.read(1024 * 1024), b''):
                fout.write(chunk)
                digest.update(chunk)
                total_size += len(chunk)
            fout.flush()
            os.fsync(fout.fileno())
        os.replace(tmp_path, dst_path)
        return total_size, digest.hexdigest()
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise

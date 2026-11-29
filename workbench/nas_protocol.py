"""SMB v2 file contract shared with the NAS request indexer."""
import hashlib
import json
import os
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path

DEFAULT_SHARE = r'\\192.168.1.141\团队文件-HTC-套图交接'
MAX_IMAGE = 25 * 1024 * 1024
MAX_REQUEST = 16 * 1024 * 1024
MAX_ITEMS = 20000
MAX_RECEIPT = 32 * 1024 * 1024
URL = re.compile(r'https://images\.htcerp\.app/asset/v2/[a-f0-9]{32}\.jpg')
HASH = re.compile(r'[a-f0-9]{64}')
INVALID_TEXT = re.compile(r'[\x00-\x1f\ud800-\udfff\ufffe\uffff]')
RESERVED = re.compile(r'(con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\.|$)', re.I)


def length(value):
    return len(value.encode('utf-16-le')) // 2


def component(value, limit=150):
    if (not isinstance(value, str) or not value or value != value.strip() or value.endswith('.')
            or INVALID_TEXT.search(value) or re.search(r'[<>:"/\\|?*]', value)
            or length(value) > limit or RESERVED.match(value)):
        raise ValueError(f'NAS 名称无效：{value!r}')
    return value


def segments(relative):
    if not isinstance(relative, str) or INVALID_TEXT.search(relative) or length(relative) > 1800:
        raise ValueError('NAS 相对路径无效或过长')
    return [component(part) for part in relative.split('/')]


def filesystem_path(path):
    value = str(path)
    if os.name != 'nt' or not path.is_absolute() or len(value) < 230 or value.startswith('\\\\?\\'):
        return path
    if value.startswith('\\\\'):
        return Path('\\\\?\\UNC\\' + value[2:])
    return Path('\\\\?\\' + value)


def child(root, relative):
    """Only traverse regular components below the configured share or local spool."""
    path = root
    for part in segments(relative):
        path = filesystem_path(path / part)
        if path.is_symlink() or path.is_junction():
            raise ValueError('NAS 路径包含链接或目录联接：' + str(path))
    return path


def stored_spelling(root, relative):
    """SMB accepts case variants; the NAS indexer subsequently opens exact Linux paths."""
    parts = segments(relative)
    for index, name in enumerate(parts):
        try:
            with os.scandir(root) as entries:
                stored = next((entry.name for entry in entries if entry.name.lower() == name.lower()), name)
        except FileNotFoundError:
            break
        except PermissionError:
            # A drop folder may allow writing to a known path without allowing enumeration.
            stored = name
        parts[index] = stored
        root = child(root, stored)
    return '/'.join(parts)


def options(value, share, default_product):
    if not isinstance(value, dict):
        raise ValueError('请提供 NAS 运营和保存目录')
    operator = component(value.get('operatorId'), 64)
    if operator != operator.lower():
        raise ValueError('运营标识须使用小写')
    product = value.get('product')
    if product is None or isinstance(product, str) and not product.strip():
        product = default_product
    if (not isinstance(product, str) or not product.strip() or INVALID_TEXT.search(product)
            or length(product) > 150):
        raise ValueError('产品名称须为 1–150 个有效字符')
    parent = value.get('parentDirectory', operator)
    if not isinstance(parent, str):
        raise ValueError('请选择该运营的 NAS 保存目录')
    path = Path(parent)
    if path.is_absolute():
        try:
            parent = path.relative_to(share / 'incoming' / '成品').as_posix()
        except ValueError:
            raise ValueError('保存目录必须位于 NAS 成品区内') from None
    parent = parent.replace('\\', '/')
    operator_directory = segments(parent)[0]
    if operator_directory.lower() != operator:
        raise ValueError('保存目录必须位于所选运营目录内')
    # Older clients may submit their saved path. Only the operator component is taken from it.
    if value.get('groupByProduct') is True:
        product_dir = component(re.sub(r'[<>:"/\\|?*]', '-', product.strip()).rstrip(' .'))
        if len(product_dir.encode('utf-8')) > 255:
            raise ValueError('产品分组目录名称过长')
        operator_directory += '/' + product_dir
    return dict(operatorId=operator, product=product.strip(), parentDirectory=operator_directory)


def encoded(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'), allow_nan=False).encode('utf-8')


def digest(data):
    return hashlib.sha256(data).hexdigest()


def file_hash(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def manifest_document(identity, items):
    return dict(schemaVersion=2, **{key: identity[key] for key in
                ('operatorId', 'product', 'batchId', 'exportId', 'sourceDirectory')}, items=items)


def manifest_bytes(identity, items):
    request = manifest_document(identity, items)
    segments(request['sourceDirectory'])
    for item in items:
        segments(request['sourceDirectory'] + '/' + item['file'])
    raw = encoded(request)
    if len(items) > MAX_ITEMS or len(raw) > MAX_REQUEST:
        raise ValueError('NAS 清单超过单批张数或字节上限')
    return raw


class DestinationConflict(ValueError):
    pass


def publish(target, expected, write, checkpoint):
    """Never replace a final image or another request, including a racing writer."""
    return _publish(target, expected, write, checkpoint, fresh_jpeg=False)


def publish_jpeg(target, source, expected, *, reserved):
    """Check the exact local stream while copying. Only new images in our own directory skip SMB reads."""
    def copy(stream):
        checksum = hashlib.sha256()
        with source.open('rb') as image:
            size = os.fstat(image.fileno()).st_size
            if not 4 <= size <= MAX_IMAGE or image.read(2) != b'\xff\xd8':
                raise ValueError('NAS 成品不是完整的 25 MiB 以内 JPG：' + target.name)
            image.seek(-2, os.SEEK_END)
            if image.read(2) != b'\xff\xd9':
                raise ValueError('NAS 成品缺少 JPG 结束标记：' + target.name)
            image.seek(0)
            while chunk := image.read(1024 * 1024):
                if stream.write(chunk) != len(chunk):
                    raise OSError('NAS 图片写入不完整')
                checksum.update(chunk)
        if checksum.hexdigest() != expected:
            raise ValueError('本机成品与原出图清单哈希不符：' + source.name)

    if target.suffix.lower() not in ('.jpg', '.jpeg'):
        raise ValueError('NAS 成品必须为 JPG')
    return _publish(target, expected, copy, lambda: None, fresh_jpeg=reserved is True)


def _publish(target, expected, write, checkpoint, *, fresh_jpeg):
    target.parent.mkdir(parents=True, exist_ok=True)

    def verify():
        if target.is_symlink() or target.is_junction() or not target.is_file() or file_hash(target) != expected:
            raise DestinationConflict('已有文件内容不同：' + str(target))

    if target.exists():
        verify()
        return False
    temporary = filesystem_path(target.with_name(target.name + '.part'))
    try:
        stream = temporary.open('xb')
    except FileExistsError:
        # A previous process may have left a partial; only remove a temporary file we created.
        temporary = filesystem_path(target.with_name(uuid.uuid4().hex + '.part'))
        stream = temporary.open('xb')
    try:
        with stream:
            write(stream)
            stream.flush()
            os.fsync(stream.fileno())
        if not fresh_jpeg and file_hash(temporary) != expected:
            raise ValueError('文件复制校验失败：' + target.name)
        checkpoint()
        if os.name == 'nt':
            os.rename(temporary, target)  # Windows will not replace an existing destination.
            temporary = None
        else:
            os.link(temporary, target)
        if not fresh_jpeg:
            verify()
        return True
    except OSError:
        # A failed SMB acknowledgement can arrive after rename actually committed.
        if not target.exists():
            raise
        verify()
        return False
    finally:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass  # A disconnected share can retain a private .part. It is never accepted as a final file.


def read_json(path, limit):
    with path.open('rb') as stream:
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise ValueError('NAS 文件超过允许大小')
    value = json.loads(data.decode('utf-8-sig'))
    if not isinstance(value, dict):
        raise ValueError('NAS 文件内容无效')
    return value


def utc_time(value):
    if not isinstance(value, str) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,9})?(?:Z|\+00:00)', value):
        return None
    try:
        return datetime.fromisoformat(value).astimezone(timezone.utc)
    except ValueError:
        return None


def verification_request(raw):
    manifest = json.loads(raw)
    fields = {key: manifest[key] for key in ('operatorId', 'exportId', 'batchId', 'sourceDirectory')}
    return dict(schemaVersion=1, **fields, manifestSha256=digest(raw), nonce=uuid.uuid4().hex)


def verification_receipt(share, request, count, workbook_hash):
    prefix = 'results/按请求/{operatorId}/{exportId}/verify-{nonce}.json'.format(**request)
    value = read_json(child(share, prefix), 64 * 1024)
    if type(value.get('schemaVersion')) is not int or any(value.get(k) != v for k, v in request.items()):
        raise ValueError('NAS 复核回执的编号、目录、清单或本次验证码不符')
    if value.get('status') != 'verified':
        raise ValueError('NAS 复核未通过：' + str(value.get('status') or '未知状态'))
    if (type(value.get('checkedCount')) is not int or value['checkedCount'] != count
            or value.get('workbookSha256') != workbook_hash or not utc_time(value.get('verifiedAt'))):
        raise ValueError('NAS 复核回执的图片数、工作簿哈希或核验时间无效')
    return value


def inspect_result(share, raw, *, include_items=False):
    request = json.loads(raw)
    ident = request['exportId']
    prefix = f"results/按请求/{request['operatorId']}/{ident}/"
    result = read_json(child(share, prefix + 'urls.json'), MAX_RECEIPT)
    for key in ('schemaVersion', 'exportId', 'operatorId'):
        if result.get(key) != request[key]:
            raise ValueError('NAS 回执不属于本次请求：' + key)
    status = result.get('status')
    # The deployed indexer intentionally omits batchId/sourceDirectory when it cannot parse a request.
    if status in ('request_conflict', 'invalid_request'):
        if result.get('manifestSha256') not in (None, digest(raw)):
            raise ValueError('NAS 错误回执的清单哈希与本批不符')
        message = '当前编号已接受过不同的清单' if status == 'request_conflict' else 'NAS 请求格式无效'
        return dict(status=status, message=str(result.get('error') or message),
                    acceptedManifestSha256=result.get('acceptedManifestSha256'))
    for key in ('batchId', 'sourceDirectory', 'manifestSha256'):
        if result.get(key) != (digest(raw) if key == 'manifestSha256' else request[key]):
            raise ValueError('NAS 回执与本批清单不符：' + key)
    if status in ('waiting_for_images', 'batch_mismatch'):
        lists = {key: result.get(key, []) for key in ('missing', 'mismatched')}
        if any(not isinstance(rows, list) for rows in lists.values()):
            raise ValueError('NAS 回执的图片问题明细格式无效')
        return dict(status=status, **lists)
    if status != 'ready':
        raise ValueError('未识别的 NAS 回执状态')
    expected = {item['file']: item for item in request['items']}
    items = result.get('items')
    if not isinstance(items, list) or len(items) != len(expected):
        raise ValueError('回执图片数量与本批清单不一致')
    urls = set()
    for item in items:
        if not isinstance(item, dict) or not isinstance(item.get('file'), str):
            raise ValueError('回执图片字段无效')
        match = expected.pop(item['file'], None)
        url = item.get('url')
        if (not match or type(item.get('slot')) is not int or any(item.get(k) != v for k, v in match.items())
                or not isinstance(url, str) or not URL.fullmatch(url) or url in urls):
            raise ValueError('回执中的图片、SKU、图位、哈希或公网链接不匹配')
        urls.add(url)
    book = result.get('workbook')
    name = f'urls-{ident}.xlsx'
    if (not isinstance(book, dict) or book.get('file') != name or not isinstance(book.get('sha256'), str)
            or not HASH.fullmatch(book['sha256'])):
        raise ValueError('回执指定的 Excel 与本批不符')
    workbook = child(share, prefix + name)
    if file_hash(workbook) != book['sha256']:
        raise ValueError('本批 Excel 内容校验失败')
    detail = dict(status='ready', workbook=str(workbook), workbookSha256=book['sha256'], imageCount=len(items))
    if utc_time(result.get('verifiedAt')):
        detail['verifiedAt'] = result['verifiedAt']
    if include_items:
        detail['items'] = items
    return detail

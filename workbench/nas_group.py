"""Plan NAS request boundaries and assemble a verified, single Excel delivery."""
import json
from io import BytesIO
from itertools import groupby
from xml.sax.saxutils import escape
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

import nas_protocol as smb


def part_identity(identity, number):
    return dict(identity, exportId=f"{identity['exportId']}-{number}",
                batchId=f"{identity['batchId']}-{number}")


def partition(identity, items):
    # Reservations can append a suffix to the directory. Budget its full filename capacity.
    parent = identity['sourceDirectory'].rsplit('/', 1)[0]
    measured = dict(identity, sourceDirectory=parent + '/' + 'x' * 255)
    size = sum(len(smb.encoded(item)) + 1 for item in items)
    if len(items) <= smb.MAX_ITEMS and size + len(smb.encoded(smb.manifest_document(measured, []))) - 1 <= smb.MAX_REQUEST:
        return [len(items)]
    ends = []
    offset = count = used = 0
    capacity = smb.MAX_REQUEST - len(smb.encoded(smb.manifest_document(part_identity(measured, len(items)), []))) + 1
    for _, group in groupby(items, key=lambda item: item['sku']):
        group = list(group)
        cost = sum(len(smb.encoded(item)) + 1 for item in group)
        if len(group) > smb.MAX_ITEMS or cost > capacity:
            raise ValueError(f"SKU {group[0]['sku']} 的整套图片超过 NAS 单批清单上限")
        if count + len(group) > smb.MAX_ITEMS or used + cost > capacity:
            offset += count
            ends.append(offset)
            count = used = 0
        count += len(group)
        used += cost
    return [*ends, offset + count]


def seal_bytes(identity, items):
    ends = identity.get('partEnds')
    if not ends:
        return smb.manifest_bytes(identity, items)
    return smb.encoded(smb.manifest_document(identity, items) | {'partEnds': ends})


def requests(raw):
    manifest = json.loads(raw)
    ends = manifest.get('partEnds')
    if not ends:
        yield raw
        return
    items = manifest['items']
    start = 0
    for number, end in enumerate(ends, 1):
        if not start < end <= len(items):
            raise ValueError('本机分批清单位置无效')
        yield smb.manifest_bytes(part_identity(manifest, number), items[start:end])
        start = end
    if start != len(items):
        raise ValueError('本机分批清单未覆盖全部图片')


def result(share, raw, folder, expected_hash=None, expected_parts=None):
    details = []
    for part in requests(raw):
        try:
            details.append(smb.inspect_result(share, part, include_items=True))
        except FileNotFoundError:
            details.append({'status': 'awaiting_result'})
    ready = sum(detail['status'] == 'ready' for detail in details)
    progress = {'partCount': len(details), 'readyParts': ready}
    for number, detail in enumerate(details, 1):
        if detail['status'] not in ('ready', 'awaiting_result'):
            return detail | progress | {'message': f"第 {number} 批：{detail.get('message', '')}".rstrip('：')}
    if ready < len(details):
        return progress | {'status': 'awaiting_result'}
    items = [item for detail in details for item in detail['items']]
    if len({item['url'] for item in items}) != len(items):
        raise ValueError('分批回执含重复的公网链接')
    parts_hash = smb.digest(smb.encoded([detail['workbookSha256'] for detail in details]) + smb.encoded(items))
    if expected_parts and expected_parts != parts_hash:
        raise ValueError('分批回执与已汇总的链接表不一致')
    workbook = smb.child(folder, '图片链接汇总.xlsx')
    if expected_hash and workbook.is_file():
        checksum = smb.file_hash(workbook)
        if checksum != expected_hash:
            raise ValueError('本批汇总 Excel 内容校验失败')
    else:
        data = workbook_bytes(json.loads(raw), items, len(details), smb.digest(raw))
        checksum = smb.digest(data)
        if expected_hash and expected_hash != checksum:
            raise ValueError('本批汇总 Excel 内容校验失败')
        smb.publish(workbook, checksum, lambda out: out.write(data), lambda: None)
    stamps = [detail.get('verifiedAt', '') for detail in details]
    return dict(**progress, status='ready', imageCount=len(items), items=items, workbook=str(workbook),
                workbookSha256=checksum, partsSha256=parts_hash, verifiedAt=min(stamps))


MAIN = 'http://schemas.openxmlformats.org/spreadsheetml/2006/main'
OFFICE = 'http://schemas.openxmlformats.org/officeDocument/2006/relationships'
PACKAGE = 'http://schemas.openxmlformats.org/package/2006/relationships'


def sheet(rows):
    def cell(value, column, number):
        return (f'<c r="{chr(65+column)}{number}" t="inlineStr"><is><t xml:space="preserve">'
                + escape(str(value)) + '</t></is></c>')
    body = ''.join(f'<row r="{number}">'
                   + ''.join(cell(value, column, number) for column, value in enumerate(row) if value != '')
                   + '</row>' for number, row in enumerate(rows, 1))
    return (f'<worksheet xmlns="{MAIN}"><sheetViews><sheetView workbookViewId="0">'
            '<pane xSplit="1" ySplit="1" topLeftCell="B2" activePane="bottomRight" state="frozen"/>'
            '</sheetView></sheetViews><cols><col min="1" max="1" width="26" customWidth="1"/>'
            '<col min="2" max="10" width="45" customWidth="1"/></cols><sheetData>'
            + body + '</sheetData></worksheet>')


def workbook_bytes(identity, items, count, manifest_hash, *, cloud=False):
    width = max(item['slot'] for item in items)
    products = {}
    for item in items:
        sku = item['sku']
        products.setdefault(sku, [''] * width)[item['slot'] - 1] = item['url']
    rows = [['文件夹名', *(f'图片{i}' for i in range(1, width+1))]]
    rows.extend([sku, *urls] for sku, urls in products.items())
    metadata = [('字段', '值'), ('运营', identity['operatorId']), ('产品', identity['product']),
                ('批次编号', identity['batchId']), ('导出编号', identity['exportId']),
                ('云图业务账号', identity['groupLabel']) if cloud else ('成品相对目录', identity['sourceDirectory']),
                ('清单 SHA-256', manifest_hash),
                ('图片数量', len(items)), ('链接来源', '云图工作台') if cloud else ('NAS 分批数', count)]
    types = 'application/vnd.openxmlformats-officedocument.spreadsheetml.'
    content = [
        ('[Content_Types].xml', '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
         '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
         '<Default Extension="xml" ContentType="application/xml"/>'
         f'<Override PartName="/xl/workbook.xml" ContentType="{types}sheet.main+xml"/>'
         + ''.join(f'<Override PartName="/xl/worksheets/sheet{i}.xml" ContentType="{types}worksheet+xml"/>'
                   for i in (1, 2)) + '</Types>'),
        ('_rels/.rels', f'<Relationships xmlns="{PACKAGE}">'
         f'<Relationship Id="rId1" Type="{OFFICE}/officeDocument" Target="xl/workbook.xml"/></Relationships>'),
        ('xl/workbook.xml', f'<workbook xmlns="{MAIN}" xmlns:r="{OFFICE}"><sheets>'
         '<sheet name="产品图片链接" sheetId="1" r:id="rId1"/><sheet name="批次信息" sheetId="2" r:id="rId2"/>'
         '</sheets></workbook>'),
        ('xl/_rels/workbook.xml.rels', f'<Relationships xmlns="{PACKAGE}">'
         + ''.join(f'<Relationship Id="rId{i}" Type="{OFFICE}/worksheet" Target="worksheets/sheet{i}.xml"/>'
                   for i in (1, 2)) + '</Relationships>'),
        ('xl/worksheets/sheet1.xml', sheet(rows)),
        ('xl/worksheets/sheet2.xml', sheet(metadata)),
    ]
    buffer = BytesIO()
    with ZipFile(buffer, 'w') as workbook:
        for name, xml in content:
            workbook.writestr(ZipInfo(name), xml, compress_type=ZIP_DEFLATED)
    return buffer.getvalue()

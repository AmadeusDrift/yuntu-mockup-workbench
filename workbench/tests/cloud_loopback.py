"""Called by cloud-loopback.cjs against the local Cloudflare emulator."""
import hashlib
import json
import os
import sqlite3
from pathlib import Path
import sys
import tempfile
import time
from unittest.mock import patch
from urllib import request
from xml.etree import ElementTree
from zipfile import ZipFile
import uuid

code = Path(__file__).resolve().parents[1]
if os.environ.get('MOCKUP_QA_DESKTOP'):
    resources=Path(os.environ['MOCKUP_QA_DESKTOP']).parent/'resources'/'app'
    code=resources/'workbench'
    os.environ['MOCKUP_RUNTIME_ROOT']=str(resources/'python')
sys.path.insert(0,str(code))
import bootstrap
from PIL import Image
import test_export_rules as fixtures
from cloud_export import assemble, read_json

root = Path(tempfile.mkdtemp(prefix='mockup-cloud-', dir=Path(__file__).resolve().parents[2]/'.analysis-temp'))
print('QA directory',root,flush=True)
_, source, _, settings = fixtures.make_batch(root, tuple(f'art{i}.png' for i in range(36)))
for i,art in enumerate(sorted(source.iterdir())):
    Image.new('RGB',(24,24),(i*5,255-i*3,i*7)).save(art)
template_manifest=root/'cache'/'template.json'
template=read_json(template_manifest)
template['scenes']=[]
for scene in range(7):
    name=f'scene-{scene}.png'
    Image.new('RGB',(24,24),(scene*35,120,255-scene*30)).save(root/'cache'/name)
    template['scenes'].append(dict(name=f'Scene {scene}',width=24,height=24,slots=1,
        ops=[dict(kind='static',asset=name),dict(kind='slot',native_size=[12,12],
            quad=[[0,0],[12,0],[12,12],[0,12]],opacity=255)]))
template_manifest.write_text(json.dumps(template))
app = fixtures.ExportRuleTests.batch_service(root)
for t in app.templates:
    t['scenes']=[dict(t['scenes'][0],id=str(i),name=str(i)) for i in range(1,8)]
cloud = app.cloud
base = 'http://127.0.0.1:'+os.environ['MOCKUP_QA_PORT']
legacy = bool(os.environ.get('MOCKUP_QA_LEGACY'))
cloud_options = dict(product='QA 多模板')
if legacy:
    cloud_options.update(operatorId='alpha', groupId=os.environ['MOCKUP_QA_GROUP'])
def call(endpoint, payload=None):
    body=json.dumps(payload).encode() if payload else None
    with request.urlopen(request.Request(base+'/api/'+endpoint,data=body,headers={
        'Content-Type':'application/json','X-Device-Id':cloud.device}),timeout=15) as resp:
        return json.load(resp)
cloud._call = call
assert any(p['username']=='alpha' and p['available'] for p in cloud.operators()['profiles'])

def until(check):
    end=time.monotonic()+100
    while time.monotonic()<end:
        if check():
            return
        for job in cloud.jobs.values():
            if job['upload']=='failed' or job['render']=='interrupted':
                raise AssertionError(job)
        time.sleep(.05)
    raise AssertionError(list(cloud.jobs.values()))

queued=dict(request_id=str(uuid.uuid4()),ids=['a'], input=str(source),settings=settings,cloud=cloud_options,limit=2)
if not legacy:
    queued.update(output=str(root/'queue-output'),settings=dict(settings,output_layout='flat'))
manifest=app.manifest
seen=[]
observed_b=0
def observe(template):
    global observed_b
    if template['id']=='b':observed_b+=1
    if template['id']=='b' and observed_b==(1 if legacy else 2):
        until(lambda:any(j['confirmed']>0 and j['render']=='running' for j in cloud.jobs.values()))
        seen.append('first PSD already uploading before second PSD render')
        ident=app.task['cloudExportId']
        assert cloud.jobs[ident]['retryAttempt']==1
        def first_template_metrics():
            with app.lock:
                return next((j for j in cloud.job_snapshots() if j['exportId']==ident and j.get('telemetry')), None)
        until(first_template_metrics)
        live = first_template_metrics()
        assert live['telemetry']['phase'] in ('preparing','waiting','transferring','confirming','retrying')
        assert live['groupConfirmed'][0]['confirmed'] > 0
        assert live['groupConfirmed'][1]['confirmed'] == live['groupGenerated'][1] == 0
        cloud.command(ident,'pause')
        until(lambda:cloud.active is None)
        cloud.command(ident,'retry')
        seen.append('resumed from native checkpoint before second PSD')
    if app.task.get('queue_id'):
        assert any(j['render']=='complete' and j['upload']!='ready' for j in cloud.jobs.values())
        if 'second batch renders during first upload' not in seen:seen.append('second batch renders during first upload')
    path=manifest(template)
    if template['id']=='b':
        m=read_json(path)
        for scene in m['scenes']:scene['ops'][1]['quad']=[[12,12],[24,12],[24,24],[12,24]]
        path.write_text(json.dumps(m))
    return path

original_session = cloud.session
session_failures = []
def recover_session(operator):
    if cloud.active and not session_failures:
        session_failures.append(operator)
        raise ConnectionResetError('QA temporary connection reset')
    return original_session(operator)

with patch.object(app,'manifest',side_effect=observe), patch.object(cloud,'session',side_effect=recover_session):
    a=app.batch(['a','b'],source,'' if legacy else root/'direct-output',settings|{'naming':dict(folder='{name}',image='{scene:02}',start=1)},
                cloud=cloud_options)['cloudId']
    b=app.queue.add(dict(queued, auto_start=True))['cloudId']
    assert app.queue.add(dict(queued, auto_start=True))['cloudId']==b
    until(lambda:len(cloud.jobs)==2 and all(j.get('cleanup')=='done' if legacy else j['upload']=='ready' for j in cloud.jobs.values()))
assert len(seen)==3, seen
for ident in (a,b):
    folder=cloud.root/ident
    items=read_json(folder/'items.json')
    batch=read_json(folder/'plan.json')['cloud']
    receipt=read_json(folder/'urls.json')
    job=cloud.jobs[ident]
    assert job['groupGenerated']==job['groupImageCounts']
    assert [g['confirmed'] for g in job['groupConfirmed']]==job['groupImageCounts']
    assert all(g['completeSets']==job['groupSetCount'] and not g['partialSets'] for g in job['groupConfirmed'])
    assert not any(j['exportId']==ident and 'telemetry' in j for j in cloud.job_snapshots())
    links={r['number']:r['url'] for r in receipt['rows']}
    workbook = folder/'产品图片链接.xlsx' if legacy else Path(cloud.jobs[ident]['workbookPath'])
    with ZipFile(workbook) as book:
        xml=ElementTree.fromstring(book.read('xl/worksheets/sheet1.xml'))
        records=[[c.text for c in row.findall('.//{*}t')] for row in xml.findall('.//{*}row')]
    table={r[0]:r[1:] for r in records[1:]}
    assert len(table)==len(items)//7
    if ident==b:assert list(table)==['001','002']
    assert len({i['sha256'] for i in items})==len(items),'synthetic images must all be distinguishable'
    for n,item in enumerate(items,1):
        url=table[item['sku']][item['slot']-1]
        assert url==links[n]
        assert hashlib.sha256(request.urlopen(base+url.removeprefix(cloud.api)).read()).hexdigest()==item['sha256']
    if legacy:
        assert not list((folder/'images').iterdir())
    else:
        with sqlite3.connect(folder/'spool.sqlite3') as ledger:
            saved = [Path(p) for p, in ledger.execute('select path from cloud_sources order by number')]
        assert not (folder/'images').exists() and len(saved)==len(items)
        assert all(hashlib.sha256(p.read_bytes()).hexdigest()==item['sha256'] for p,item in zip(saved,items))
        output = root/('direct-output' if ident==a else 'queue-output')
        assert all(p.is_relative_to(output) for p in [*saved,workbook])
        assert len(list(output.rglob('*.xlsx')))==1
    other=cloud.root/(a if ident==b else b)
    with patch('cloud_export.read_json',side_effect=lambda p:read_json(other/'urls.json' if p.name=='urls.json' else p)):
        try:assemble(folder,batch,cloud.api)
        except ValueError:pass
        else:raise AssertionError('cross-batch receipt accepted')
    print(ident,len(items),'JPGs, Excel verified',flush=True)
print(seen,flush=True)

if not legacy:
    # Same inputs/settings through the original manual path. Compare paths inside the
    # normal unique per-run folder as well as each complete file's actual bytes.
    for ident in (a,b):
        plan=read_json(cloud.root/ident/'plan.json')
        local=root/('manual-'+ident)
        def reference(t):
            path=manifest(t)
            if t['id']=='b':
                m=read_json(path)
                for scene in m['scenes']:scene['ops'][1]['quad']=[[12,12],[24,12],[24,24],[12,24]]
                path.write_text(json.dumps(m))
            return path
        with patch.object(app,'manifest',side_effect=reference):
            app.batch([t['id'] for t in plan['templates']],source,local,plan['settings'],plan['limit'])
            until(lambda:app.control is None)
        assert app.task['status']=='done',app.task
        for old,new in zip(cloud.jobs[ident]['resultDirectories'],app.task['results'],strict=True):
            def inventory(directory):
                d=Path(directory)
                return {p.relative_to(d).as_posix():hashlib.sha256(p.read_bytes()).hexdigest() for p in d.rglob('*.jpg')}
            assert inventory(old)==inventory(new) and inventory(new)
        assert len(cloud.jobs)==2 and not list(local.rglob('*.xlsx'))
    print('Both manual exports match all 518 saved filenames and JPG hashes.',flush=True)

"""Verify shipped desktop selection using real artwork and a real cached PSD."""
import json, os, sys, subprocess, time, shutil, hashlib
from pathlib import Path
root=Path(__file__).resolve().parents[2]
sys.path.insert(0,str(root/'workbench'))
import bootstrap
from PIL import Image
sys.path.insert(0,str(root/'workbench/desktop'))
import installer_helper
version=json.loads((root/'workbench/desktop/package.json').read_text(encoding='utf-8'))['version']
target=root/('release/套图工作台-v'+version)
run=root/'output'/('实际印花选择验证-'+time.strftime('%Y%m%d-%H%M%S'))
run.mkdir(parents=True)
data,src,output=(run/name for name in ('profile','input','exports'))
for p in (data,src,output):p.mkdir()
baseline=root/'output/旋转桌面插-正式修复-20261113-123558/验证配置'
templates=json.loads((baseline/'templates.json').read_text(encoding='utf-8'))
assert len(templates)==1 and Path(templates[0]['path']).is_file()
(data/'templates.json').write_text(json.dumps(templates,ensure_ascii=False),encoding='utf-8')
shutil.copytree(baseline/'cache',data/'cache')
if (baseline/'thumbs').exists():shutil.copytree(baseline/'thumbs',data/'thumbs')
sources=[root/'output/印花调整修复验证/雪人_透明底_755x1000_300DPI.png']
sources += [Path(r'C:\Users\12079\OneDrive\Desktop\test')/f'HUXZZMC14.JA-JIT-{n:04}.png' for n in (1,2,3)]
inventory=[]
for letter,p in zip('ABCD',sources):
    dest=src/(letter+'_'+p.name);shutil.copyfile(p,dest)
    inventory.append(dict(source=str(p),test_file=dest.name,sha256=hashlib.sha256(p.read_bytes()).hexdigest()))
(run/'sources.json').write_text(json.dumps(inventory,ensure_ascii=False,indent=2),encoding='utf-8')
settings=json.loads((baseline/'preferences.json').read_text(encoding='utf-8'))['settings']
settings.update(orientation='original',naming=dict(folder='{name}',image='{scene:02}',start=1))
assert 'export_scope' not in settings and 'artwork_placements' not in settings
(data/'preferences.json').write_text(json.dumps(dict(input=str(src),output=str(output),settings=settings,limit=0,preferences_version=3)),encoding='utf-8')
env=dict(os.environ);env.pop('ELECTRON_RUN_AS_NODE',None)
log=(run/'desktop.log').open('wb')
process=subprocess.Popen([str(target/'套图工作台.exe'),'--data-dir='+str(data),'--remote-debugging-port=9343'],env=env,stdout=log,stderr=log)
print('RUN: '+str(run),flush=True)
try:
    for _ in range(150):
        if (data/'desktop-status.json').exists():break
        if process.poll() is not None:raise RuntimeError('Desktop exited')
        time.sleep(.2)
    checked=subprocess.run([str(Path.home()/'AppData/Local/Programs/node-v24.21.0-win-x64/node.exe'),str(root/'workbench/desktop/test-real-selection.cjs'),str(data),str(run)],timeout=1200)
    checked.check_returncode()
    report=json.loads((run/'verification.json').read_text(encoding='utf-8'))
    count=0
    for batch in report['batches'].values():
        for record in batch['records'].values():
            for relative in record['outputs']:
                with Image.open(Path(batch['path'])/relative) as im:
                    im.load();assert im.size==(1000,1000)
                    assert abs(im.info['dpi'][0]-72)<1
                count+=1
    report.update(version=version,decoded_outputs=count,real_template=templates[0]['name'],template_path=templates[0]['path'],sources=inventory)
    (run/'verification.json').write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
    print('PASS: decoded '+str(count)+' actual exports; report '+str(run/'verification.json'),flush=True)
finally:
    installer_helper.close_applications(target,data,30)
    process.wait(timeout=15);log.close()

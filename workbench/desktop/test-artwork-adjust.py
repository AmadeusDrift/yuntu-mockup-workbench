"""Exercise the packaged desktop with isolated user data and real PNG outputs."""
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import shutil

root = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(root / 'workbench'))
import bootstrap
from PIL import Image, ImageDraw
sys.path.insert(0, str(root / 'workbench' / 'desktop'))
import installer_helper

run = root / '.analysis-temp' / ('adjust-desktop-' + time.strftime('%Y%m%d-%H%M%S'))
run.mkdir()
if os.environ.get('ARTWORK_ADJUST_SAMPLE'):
    shutil.copyfile(os.environ['ARTWORK_ADJUST_SAMPLE'], run / 'snowman.png')
else:
    sample = Image.new('RGB', (1174, 1340), 'white')
    ImageDraw.Draw(sample).ellipse((84, 0, 1083, 1324), fill='red')
    sample.save(run / 'snowman.png')
data, source, output = (run / name for name in ('data', 'input', 'output'))
for folder in (data, source, output):
    folder.mkdir()
image = Image.new('RGBA', (240, 320))
image.paste((190, 40, 50, 255), (60, 60, 180, 260))
image.putpixel((60, 60), (0, 0, 0, 0))
image.putpixel((179, 259), (190, 40, 50, 128))
ImageDraw.Draw(image).ellipse((78, 110, 162, 195), fill='white')
image.save(source / '01-transparent.png')
white = Image.new('RGB', (240, 320), 'white')
white.paste((30, 120, 190), (40, 50, 200, 270))
ImageDraw.Draw(white).rectangle((80, 100, 160, 200), fill='white')
white.save(source / '02-white.png')
(source / 'nested').mkdir()
image.save(source / 'nested' / '03-nested.png')

version = json.loads((root / 'workbench/desktop/package.json').read_text(encoding='utf-8'))['version']
target = root / ('release/套图工作台-v' + version)
env = dict(os.environ)
env.pop('ELECTRON_RUN_AS_NODE', None)
log = (run / 'desktop.log').open('wb')
process = subprocess.Popen([str(target / '套图工作台.exe'), '--data-dir=' + str(data),
                            '--remote-debugging-port=9346'], env=env, stdout=log, stderr=log)
try:
    for _ in range(150):
        if (data / 'desktop-status.json').exists():
            break
        if process.poll() is not None:
            raise RuntimeError('Desktop exited: ' + str(run))
        time.sleep(.2)
    checked = subprocess.run([r'C:\Users\12079\AppData\Local\Programs\node-v24.21.0-win-x64\node.exe',
                              str(root / 'workbench/desktop/test-artwork-adjust.cjs'), str(run)],
                             timeout=180, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, encoding='utf-8')
    (run / 'node-test.log').write_text(checked.stdout, encoding='utf-8')
    print(checked.stdout, flush=True)
    checked.check_returncode()
    report = json.loads((run / 'result.json').read_text(encoding='utf-8'))
    cutout = json.loads((run / 'cutout-result.json').read_text(encoding='utf-8'))
    with Image.open(cutout['path']) as saved:
        assert saved.size == (755, 1000)
        assert saved.getchannel('A').getextrema() == (0, 255)
        assert saved.getchannel('A').getbbox() == (0, 0, 755, 1000)
    with Image.open(report['single']['path']) as saved:
        assert saved.size == (300, 500), saved.size
        assert saved.mode == 'RGBA'
        assert saved.getchannel('A').getextrema()[0] < 255
        assert abs(saved.info['dpi'][0] - 300) < .1
    batch = Path(report['batch'])
    exported = list(batch.rglob('*.png'))
    assert len(exported) == 3, exported
    for path in exported:
        with Image.open(path) as saved:
            assert saved.size == (400, 400), (path, saved.size)
            assert abs(saved.info['dpi'][0] - 300) < .1
    print('PASS: packaged desktop preview, single export, recursive batch, history, layouts and PNG metadata')
    print('Artifacts: ' + str(run), flush=True)
finally:
    installer_helper.close_applications(target, data, 30)
    process.wait(timeout=15)
    log.close()

"""Measure real output naming and PSD/artwork/slot binding, without decoding JPGs."""
import sys
from pathlib import Path
from statistics import median
from time import perf_counter
import json
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import bootstrap
from nas_export import product_rows
root=Path.cwd()
files=[(root/f'印花_{i:05}.png',0,0) for i in range(4009)]
templates=[f'模板_{i}' for i in range(3)]
plan=dict(input=str(root),templates=templates,scene_numbers=[(name,list(range(1,8))) for name in templates],
          settings=dict(format='jpg', input_layout='flat', naming=dict(folder='{name}',image='{scene:02}',start=1)),
          flat_plans=None)
samples=[]
for _ in range(3):
    start=perf_counter()
    rows=product_rows(plan,files,cloud=True,local_layout=True)
    samples.append(perf_counter()-start)
    assert len(rows)==84189 and len({(r['sku'],r['slot']) for r in rows})==84189
    del rows
print(json.dumps(dict(images=84189,products=12027,planMedianSeconds=round(median(samples),3))))

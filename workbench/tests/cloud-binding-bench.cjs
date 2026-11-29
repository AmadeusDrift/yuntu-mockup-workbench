'use strict';
// CPU-only microbenchmark for the binding used by the cloud uploader. No file or network I/O is timed.
const assert=require('node:assert/strict');
const {performance}=require('node:perf_hooks');
const {createCounts}=require(require('node:path').resolve(process.argv[2]||'D:/云图工作台','electron','mockup-progress.cjs'));
function run(){
  const start=performance.now();
  const counts=createCounts([7,7,7],4009);
  const indexed=performance.now();
  for(let i=counts.total;i>=1;i--){
    counts.confirm(i);counts.confirm(i);
  }
  const end=performance.now();
  assert.deepEqual(counts.snapshot(),{confirmed:84189,completeSets:12027,partialSets:0});
  return {indexMs:indexed-start,receiptsMs:end-indexed};
}
run();
const samples=Array.from({length:15},run);
const median=key=>+samples.map(s=>s[key]).sort((a,b)=>a-b)[7].toFixed(3);
console.log(JSON.stringify({images:84189,sets:12027,receipts:168378,
  medianIndexMs:median('indexMs'),medianReceiptsMs:median('receiptsMs'),
  indexBytes:4*84189+Math.ceil(84189/8)+12027}));

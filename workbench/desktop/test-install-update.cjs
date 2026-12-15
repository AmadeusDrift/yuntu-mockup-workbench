const test=require('node:test'),assert=require('node:assert/strict'),fs=require('node:fs'),vm=require('node:vm');
const fullSource=fs.readFileSync(__dirname+'/main.cjs','utf8');
const source=fullSource.split('async function installUpdate() {')[1].split('\nfunction api(')[0];
const helperSource=fullSource.split('const UPDATING_BACKEND_MESSAGE =')[1].split('\nfunction writeUpdateMarkerFile(')[0];
function loadErrorHelpers(){
 const ctx={process};
 vm.createContext(ctx);
 vm.runInContext('const UPDATING_BACKEND_MESSAGE ='+helperSource+';globalThis.exports={extractBackendError,formatStartupError,isUpdatingErrorMessage,isProcessAlive};',ctx);
 return ctx.exports;
}
function harness(task,verify=async()=>'/installer.exe',extra={}){
 let spawned=0,stopped=0,boundPid=null;
 const sequence=[];
 const updater={busy:false,state:{status:'ready'},verifiedInstaller:verify,set(s){this.state=s}};
 const context={updater,installInFlight:false,closing:false,exiting:false,app:{getPath:()=>'/program/app.exe',quit(){}},dataRoot:'/profile',path:require('node:path'),window:{destroy(){}},dialog:{showMessageBox:async()=>({response:0}),showErrorBox(){}},api:async(route)=>route==='/api/control'?{}:{task:task()},stopBackend:async()=>{stopped++;sequence.push('stopBackend')},writeUpdateHandoffLock:(ttl,phase)=>{sequence.push({handoff:true,ttl,phase})},bindUpdateHoldPid:(pid,ttl,phase)=>{boundPid={pid,ttl,phase};sequence.push({bind:pid,ttl,phase})},spawn:()=>{spawned++;sequence.push('spawn');return{pid:43210,once(event,fn){if(event==='spawn')queueMicrotask(fn)},unref(){}}},setTimeout,...extra};
 vm.createContext(context);vm.runInContext('async function installUpdate() {'+source,context);
 return {context,updater,run:()=>context.installUpdate(),counts:()=>({spawned,stopped,boundPid,sequence})};
}
test('concurrent installation requests execute one installer and transition stopping -> 45s handoff -> installer PID lock',async()=>{
 let release;const gate=new Promise(r=>release=r);const h=harness(()=>({status:'idle'}),async()=>{await gate;return '/installer.exe'});
 const first=h.run(),second=h.run();release();await Promise.all([first,second]);
 assert.deepEqual(h.counts(),{
  spawned:1,
  stopped:1,
  boundPid:{pid:43210,ttl:600,phase:'installer'},
  sequence:['stopBackend',{handoff:true,ttl:45,phase:'handoff'},'spawn',{bind:43210,ttl:600,phase:'installer'}]
 });
});
test('failed task checkpoint keeps backend running and permits retry',async()=>{
 let reads=0;const h=harness(()=>++reads===1?{status:'running'}:{status:'failed',error:'disk full'});
 await h.run();assert.deepEqual(h.counts(),{spawned:0,stopped:0,boundPid:null,sequence:[]});assert.match(h.updater.state.message,/disk full/);assert.equal(h.context.installInFlight,false);
});
test('extractBackendError strips Command failed and Python Traceback and matches updating errors strictly',()=>{
 const {extractBackendError,formatStartupError,isUpdatingErrorMessage}=loadErrorHelpers();
 const updatingErr=Object.assign(
  new Error('Command failed: "C:\\app\\python.exe" -I -X utf8 -B "C:\\app\\backend_process.py" --data-root C:\\data\nTraceback (most recent call last):\n  File "C:\\app\\backend_process.py", line 222, in <module>\n    main()\n  File "C:\\app\\backend_process.py", line 136, in ensure_backend\n    raise RuntimeError(\'套图工作台正在更新，请稍后重新连接。\')\nRuntimeError: 套图工作台正在更新，请稍后重新连接。\n'),
  {stderr:'Traceback (most recent call last):\n  File "C:\\app\\backend_process.py", line 222, in <module>\n    main()\n  File "C:\\app\\backend_process.py", line 136, in ensure_backend\n    raise RuntimeError(\'套图工作台正在更新，请稍后重新连接。\')\nRuntimeError: 套图工作台正在更新，请稍后重新连接。\n'}
 );
 const extracted=extractBackendError(updatingErr);
 assert.equal(extracted,'套图工作台正在更新，请稍后重新连接。');
 assert.doesNotMatch(extracted,/Command failed|Traceback/);
 const formattedUpdating=formatStartupError(updatingErr);
 assert.equal(formattedUpdating.updating,true);
 assert.equal(formattedUpdating.title,'套图工作台正在更新');
 assert.equal(formattedUpdating.message,'套图工作台正在后台更新，请等待更新完成后重新打开。');

 // Unrelated errors mentioning "正在更新" (e.g. cache update failure) must NOT be misclassified as app updating.
 assert.equal(isUpdatingErrorMessage('正在更新缓存失败'),false);
 assert.equal(isUpdatingErrorMessage('工作台后台启动超时\n最近日志：正在更新缓存失败'),false);
 const cacheErr=formatStartupError(new Error('正在更新缓存失败'));
 assert.equal(cacheErr.updating,false);
 assert.equal(cacheErr.title,'套图工作台未能打开');
 assert.equal(cacheErr.message,'正在更新缓存失败');

 const timeoutErr=Object.assign(new Error('Command failed: python.exe'),{
  stderr:'Traceback (most recent call last):\n  File "backend_process.py", line 149, in ensure_backend\n    raise RuntimeError(...)\nRuntimeError: 工作台后台启动超时，请检查 C:\\data\\backend.log\n最近日志：ModuleNotFoundError: No module named foo\n'
 });
 const formattedTimeout=formatStartupError(timeoutErr);
 assert.equal(formattedTimeout.updating,false);
 assert.equal(formattedTimeout.title,'套图工作台未能打开');
 assert.equal(formattedTimeout.message,'工作台后台启动超时，请检查 C:\\data\\backend.log\n最近日志：ModuleNotFoundError: No module named foo');
 assert.doesNotMatch(formattedTimeout.message,/Command failed|Traceback/);

 const killedErr=Object.assign(new Error('Command failed: python.exe'),{stderr:'',killed:true});
 assert.match(extractBackendError(killedErr),/超时/);

 const truncatedTb=Object.assign(new Error('Command failed: python.exe'),{stderr:'Traceback (most recent call last):\n  File "a.py", line 1\n    broken()\n'});
 assert.doesNotMatch(extractBackendError(truncatedTb),/File "a\.py"|broken\(\)/);
});

test('installUpdate proceeds directly when backend is already offline (ECONNREFUSED) without deadlocking',async()=>{
 const routes=[];
 const h=harness(()=>({status:'idle'}),async()=>'/installer.exe',{
  api:async(route)=>{
   routes.push(route);
   const err=new Error('connect ECONNREFUSED 127.0.0.1:54321');
   err.code='ECONNREFUSED';
   throw err;
  }
 });
 await h.run();
 assert.deepEqual(routes,['/api/state']);
 assert.equal(h.counts().stopped,1,'must still call stopBackend(true) to confirm stop and hold update lock');
 assert.equal(h.counts().spawned,1,'must launch installer when backend is already offline');
 assert.notEqual(h.updater.state.status,'error');
});

test('installUpdate prompts gently when queue has pending jobs even if current task is idle',async()=>{
 const dialogs=[];
 const pendingState={task:{status:'idle'},queue:{running:false,jobs:[{id:'q1',status:'pending'}]}};
 const canceled=harness(()=>pendingState.task,async()=>'/installer.exe',{
  api:async(route)=>route==='/api/control'?{ok:true}:pendingState,
  dialog:{showMessageBox:async(_p,opts)=>{dialogs.push(opts);return{response:1}},showErrorBox(){}}
 });
 await canceled.run();
 assert.equal(dialogs.length,1);
 assert.match(dialogs[0].detail,/待运行任务/);
 assert.match(dialogs[0].detail,/开始队列/);
 assert.equal(canceled.counts().spawned,0,'canceling pending-queue prompt aborts update');
 assert.equal(canceled.updater.state.status,'ready');

 dialogs.length=0;
 const confirmed=harness(()=>pendingState.task,async()=>'/installer.exe',{
  api:async(route)=>route==='/api/control'?{ok:true}:pendingState,
  dialog:{showMessageBox:async(_p,opts)=>{dialogs.push(opts);return{response:0}},showErrorBox(){}}
 });
 await confirmed.run();
 assert.equal(dialogs.length,1);
 assert.equal(confirmed.counts().stopped,1);
 assert.equal(confirmed.counts().spawned,1);
});

test('installUpdate extends wait by 60s after 45s and succeeds once task settles, or defers to ready without error',async()=>{
 let fakeNow=1_700_000_000_000;
 const startNow=fakeNow;
 const dialogs=[];
 const extendHarness=harness(()=>({status:'running'}),async()=>'/installer.exe',{
  Date:{now:()=>fakeNow},
  setTimeout:(fn,ms)=>{fakeNow+=ms;queueMicrotask(fn);},
  dialog:{showMessageBox:async(_p,opts)=>{dialogs.push(opts);return{response:0}},showErrorBox(){}},
  api:async(route)=>{
   if(route==='/api/control')return{ok:true};
   if(route==='/api/progress'){
    const settled=(fakeNow-startNow)>=55000;
    return{task:{status:settled?'stopped':'stopping'},nasTransfers:false,cloudTransfers:false,nasCleanups:0};
   }
   const settled=(fakeNow-startNow)>=55000;
   return{task:{status:settled?'stopped':'running'},nasTransfers:false,cloudTransfers:false,nasCleanups:0};
  }
 });
 await extendHarness.run();
 assert.equal(dialogs.length,2,'expected active-task confirm + 45s continue-wait dialog');
 assert.deepEqual([...dialogs[1].buttons],['继续等待 60 秒','暂不更新']);
 assert.equal(extendHarness.counts().stopped,1);
 assert.equal(extendHarness.counts().spawned,1);

 fakeNow=1_700_000_000_000;
 let reconnectCalls=0;
 const deferDialogs=[];
 const responses=[0,1]; // confirm update -> choose 暂不更新 at 45s
 const deferHarness=harness(()=>({status:'running'}),async()=>'/installer.exe',{
  Date:{now:()=>fakeNow},
  setTimeout:(fn,ms)=>{fakeNow+=ms;queueMicrotask(fn);},
  reconnectBackend:async()=>{reconnectCalls++;return{ok:true}},
  dialog:{showMessageBox:async(_p,opts)=>{deferDialogs.push(opts);return{response:responses.shift()??1}},showErrorBox(){}},
  api:async(route)=>route==='/api/control'?{ok:true}:{task:{status:'stopping'},nasTransfers:false,cloudTransfers:false,nasCleanups:0}
 });
 await deferHarness.run();
 assert.equal(deferDialogs.length,2);
 assert.equal(deferHarness.updater.state.status,'ready','deferring must not set error status');
 assert.equal(deferHarness.counts().stopped,0);
 assert.equal(deferHarness.counts().spawned,0);
 assert.equal(reconnectCalls,1,'deferring triggers fallback reconnect check');
});

test('installUpdate error before stoppingForUpdate triggers fallback reconnect',async()=>{
 let reconnectCalls=0;
 const h=harness(()=>({status:'running'}),async()=>'/installer.exe',{
  reconnectBackend:async()=>{reconnectCalls++;return{ok:true}},
  api:async(route)=>{
   if(route==='/api/state')return{task:{status:'idle'}};
   throw new Error('control failed');
  }
 });
 await h.run();
 assert.equal(h.updater.state.status,'error');
 assert.equal(h.context.installInFlight,false);
 assert.equal(reconnectCalls,1);
});

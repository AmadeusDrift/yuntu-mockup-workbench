'use strict';
const {app, BrowserWindow, ipcMain, dialog, Menu, Tray, nativeImage, screen, shell} = require('electron');
const {spawn, execFile} = require('node:child_process');
const {promisify} = require('node:util');
const fs = require('node:fs');
const path = require('node:path');
const http = require('node:http');
const {Updater}=require('./updater.cjs');
const runFile=promisify(execFile);

app.setName('套图工作台');
app.setAppUserModelId('com.yuntu.mockup.workbench');
app.commandLine.appendSwitch('force-renderer-accessibility');
const explicitData = process.argv.find(arg => arg.startsWith('--data-dir='));
const quitOnClose = process.argv.includes('--quit-on-close') || process.env.WORKBENCH_QUIT_ON_CLOSE === '1';
if (explicitData) app.setPath('userData', path.resolve(explicitData.slice(11)));
let dataRoot = app.getPath('userData');
let window, backend, backendStartAttempted = false;
let tray = null, trayTimer = null, trayNotified = false, trayPolling = false, trayPollFailures = 0, trayStatusLabel = '状态：空闲';
let origin = '', previousOrigin = '', exiting = false, closing = false;
let updater, installInFlight=false;
let reconnectPromise = null, lastReconnectAttemptAt = 0;
const TRAY_RECONNECT_COOLDOWN_MS = 8000;
const RENDERER_RECONNECT_COOLDOWN_MS = 3000;

async function installUpdate() {
  if(installInFlight||closing||!updater||updater.busy||updater.state.status==='installing')return;
  installInFlight=true;
  let file, stoppingForUpdate=false, shouldRecoverBackend=false;
  const isActiveSnapshot=snap=>Boolean(snap&&(
    ['running','paused','stopping'].includes(snap.task&&snap.task.status)
    ||snap.nasTransfers||snap.cloudTransfers||snap.nasCleanups
  ));
  const hasPendingQueue=snap=>Boolean(snap&&snap.queue&&Array.isArray(snap.queue.jobs)
    &&snap.queue.jobs.some(job=>job&&job.status==='pending'));
  const isOfflineErr=err=>typeof isBackendOfflineError==='function'
    ?isBackendOfflineError(err)
    :Boolean(err&&typeof err.statusCode!=='number'&&(
      ['ECONNREFUSED','ECONNRESET','EPIPE','EHOSTUNREACH','ENETUNREACH','ERR_SOCKET_CLOSED'].includes(String(err.code||'').toUpperCase())
      ||/ECONNREFUSED|ECONNRESET|socket hang up|connect ECONN/i.test(String(err.message||''))
    ));
  try {
    file=await updater.verifiedInstaller();
    if(typeof settleInFlightReconnect==='function')await settleInFlightReconnect();
    let state=null, backendOffline=typeof origin==='string'&&!origin;
    if(!backendOffline){
      try {
        state=await api('/api/state');
      } catch(err) {
        if(isOfflineErr(err)) backendOffline=true;
        else throw err;
      }
    }
    if(!backendOffline){
      const activeWork=isActiveSnapshot(state);
      const pendingQueue=hasPendingQueue(state);
      if(activeWork) {
        if(typeof showMainWindow==='function')showMainWindow();
        const parent=window&&(!window.isDestroyed||!window.isDestroyed())?window:undefined;
        const detail=pendingQueue
          ?'更新后可在“批次记录”继续处理；队列里的待运行任务也会保留，重新打开后点击「开始队列」即可继续。'
          :'更新后可在“批次记录”继续处理。';
        const result=await dialog.showMessageBox(parent,{type:'question',title:'保存进度并更新',message:'当前还有套图任务，是否保存进度后安装更新？',detail,buttons:['保存并更新','稍后安装'],defaultId:1,cancelId:1});
        if(result.response!==0){shouldRecoverBackend=true;return;}
      } else if(pendingQueue) {
        if(typeof showMainWindow==='function')showMainWindow();
        const parent=window&&(!window.isDestroyed||!window.isDestroyed())?window:undefined;
        const result=await dialog.showMessageBox(parent,{type:'question',title:'确认安装更新',message:'队列里还有待运行任务，是否立即安装更新？',detail:'队列里还有待运行任务，更新完成后会保留，重新打开后点击「开始队列」即可继续。',buttons:['继续更新','稍后安装'],defaultId:1,cancelId:1});
        if(result.response!==0){shouldRecoverBackend=true;return;}
      }
      updater.set({status:'installing',message:'正在保存进度，请稍候…'});
      // Require a successful task stop before handing over to the installer.
      const wasActive=['running','paused','stopping'].includes(state.task&&state.task.status);
      await api('/api/control',{action:'prepare-update'});
      let waitDeadline=Date.now()+45000;
      const budget=()=>Math.max(500,Math.min(3000,waitDeadline-Date.now()));
      let latest=await api('/api/progress',undefined,budget());
      while(isActiveSnapshot(latest)){
        const left=waitDeadline-Date.now();
        if(left<=0){
          if(typeof showMainWindow==='function')showMainWindow();
          const parent=window&&(!window.isDestroyed||!window.isDestroyed())?window:undefined;
          const waitChoice=await dialog.showMessageBox(parent,{
            type:'question',
            title:'正在保存进度',
            message:'当前任务仍在保存进度，是否继续等待？',
            detail:'大文件导出或同步可能较慢。选择“继续等待 60 秒”将继续等待保存完成后自动安装更新；选择“暂不更新”将退出本次更新流程，可稍后再试。',
            buttons:['继续等待 60 秒','暂不更新'],
            defaultId:0,
            cancelId:1
          });
          if(waitChoice.response!==0){
            updater.set({status:'ready',message:'已暂缓更新，可稍后点击“安装并重启”继续。'});
            shouldRecoverBackend=true;
            return;
          }
          waitDeadline=Date.now()+60000;
          latest=await api('/api/progress',undefined,budget());
          continue;
        }
        await new Promise(r=>setTimeout(r,Math.min(250,left)));
        latest=await api('/api/progress',undefined,budget());
      }
      latest=await api('/api/state',undefined,Math.max(3000,budget()));
      if(wasActive&&(latest.task.status==='failed'||latest.task.error))throw new Error('任务未能成功保存，请先处理：'+(latest.task.error||latest.task.message));
    } else {
      updater.set({status:'installing',message:'正在准备安装更新，请稍候…'});
    }
    stoppingForUpdate=true;closing=true;
    if(typeof settleInFlightReconnect==='function')await settleInFlightReconnect();
    await stopBackend(true);
    if(typeof writeUpdateHandoffLock==='function')writeUpdateHandoffLock(45,'handoff');
    const installer=spawn(file,['/AUTORESTART','/PROFILE="'+dataRoot+'"','/D='+path.dirname(app.getPath('exe'))],{detached:true,stdio:'ignore',windowsHide:false,windowsVerbatimArguments:true});
    await new Promise((resolve,reject)=>{installer.once('spawn',resolve);installer.once('error',reject)});
    if(installer&&installer.pid&&typeof bindUpdateHoldPid==='function')bindUpdateHoldPid(installer.pid,600,'installer');
    installer.unref();
    if(typeof destroyTray==='function')destroyTray();
    exiting=true;if(window&&(!window.isDestroyed||!window.isDestroyed()))window.destroy();app.quit();
  } catch(error) {
    const message=typeof extractBackendError==='function'?extractBackendError(error):(error&&error.message?error.message:String(error));
    updater.set({status:'error',message:'安装未启动：'+message});
    if(stoppingForUpdate){
      const ownPid=typeof process!=='undefined'&&process&&Number.isInteger(process.pid)?process.pid:undefined;
      if(typeof backendCommand==='function')await backendCommand(['--data-root',dataRoot,'--clear-update',...(ownPid?['--update-pid',String(ownPid)]:[])]).catch(()=>{});
      if(typeof clearUpdateMarkerFiles==='function')clearUpdateMarkerFiles(ownPid);
      if(typeof destroyTray==='function')destroyTray();
      dialog.showErrorBox('更新未完成','请重新打开软件重试。原程序和数据仍保留。\n'+message);exiting=true;app.quit();
    } else {
      shouldRecoverBackend=true;
    }
  } finally {
    if(!exiting&&stoppingForUpdate)closing=false;
    installInFlight=false;
    if(shouldRecoverBackend&&!exiting&&!closing&&typeof reconnectBackend==='function'){
      reconnectBackend({force:true,reason:'install-update-recover'}).catch(()=>{});
    }
  }
}

function api(route, body, timeoutMs = 15000) {
  return new Promise((resolve, reject) => {
    const data = body === undefined ? null : Buffer.from(JSON.stringify(body));
    const req = http.request(origin + route, {method:data?'POST':'GET',headers:data?{
      'Content-Type':'application/json','X-Workbench':'1','Content-Length':data.length}:{}}, response => {
      const chunks=[];
      response.on('data', chunk=>chunks.push(chunk));
      response.on('end',()=>{try {
        const result=JSON.parse(Buffer.concat(chunks).toString('utf8'));
        if(response.statusCode>=400||result.error){
          const error=new Error(result.error||'本地处理未完成');
          error.statusCode=response.statusCode;
          reject(error);
        }
        else resolve(result);
      } catch(error){error.statusCode=response.statusCode;reject(error)}});
    });
    req.setTimeout(timeoutMs,()=>req.destroy(new Error('本地处理响应超时')));
    req.on('error',reject);
    if(data)req.write(data);
    req.end();
  });
}

function isTrustedOriginUrl(url, targetOrigin = origin) {
  if (typeof url !== 'string' || !url || typeof targetOrigin !== 'string' || !targetOrigin) return false;
  try {
    return new URL(url).origin === new URL(targetOrigin).origin;
  } catch {
    return false;
  }
}

function resolveWindowTargetUrl(currentUrl, nextOrigin) {
  const base = new URL(String(nextOrigin || '').replace(/\/+$/, '') + '/');
  if (typeof currentUrl === 'string' && currentUrl) {
    try {
      const parsed = new URL(currentUrl);
      if (parsed.protocol === 'http:' && (parsed.hostname === '127.0.0.1' || parsed.hostname === 'localhost')) {
        const pathname = parsed.pathname && parsed.pathname.startsWith('/') ? parsed.pathname : '/';
        return `${base.origin}${pathname}${parsed.search || ''}${parsed.hash || ''}`;
      }
    } catch {}
  }
  return base.href;
}

function isBackendOfflineError(error) {
  if (!error || typeof error.statusCode === 'number') return false;
  const code = String(error.code || '').toUpperCase();
  if (['ECONNREFUSED', 'ECONNRESET', 'EPIPE', 'EHOSTUNREACH', 'ENETUNREACH', 'ERR_SOCKET_CLOSED'].includes(code)) return true;
  const msg = String(error.message || '');
  return /ECONNREFUSED|ECONNRESET|socket hang up|connect ECONN/i.test(msg);
}

function hasPendingQueueJobs(snapshot) {
  const jobs = snapshot && snapshot.queue && Array.isArray(snapshot.queue.jobs) ? snapshot.queue.jobs : [];
  return jobs.some(job => job && job.status === 'pending');
}

function trusted(event, options = {}) {
  const frameUrl = event && event.senderFrame ? event.senderFrame.url : '';
  const allowed = isTrustedOriginUrl(frameUrl, origin)
    || (options.allowPreviousOrigin && Boolean(previousOrigin) && isTrustedOriginUrl(frameUrl, previousOrigin));
  if (!window || event.sender !== window.webContents || !event.senderFrame || !allowed) {
    throw new Error('操作来源无效');
  }
}

function hasActiveWork(snapshot) {
  if (!snapshot || typeof snapshot !== 'object') return false;
  const status = snapshot.task && snapshot.task.status;
  return ['running', 'paused', 'stopping'].includes(status)
    || Boolean(snapshot.nasTransfers)
    || Boolean(snapshot.cloudTransfers)
    || Boolean(snapshot.nasCleanups);
}

function formatTrayStatus(snapshot) {
  if (!snapshot || typeof snapshot !== 'object') return '状态：空闲';
  const status = snapshot.task && snapshot.task.status;
  const uploading = Boolean(snapshot.nasTransfers || snapshot.cloudTransfers);
  const cleaning = Boolean(snapshot.nasCleanups);
  if (status === 'stopping') return '状态：正在停止…';
  if (status === 'running') return uploading ? '状态：套图与上传中…' : '状态：套图中…';
  if (status === 'paused') return '状态：已暂停';
  if (uploading) return '状态：上传中…';
  if (cleaning) return '状态：正在清理…';
  return '状态：空闲';
}

const UPDATING_BACKEND_MESSAGE = '套图工作台正在更新，请稍后重新连接。';
const UPDATING_FRIENDLY_MESSAGE = '套图工作台正在后台更新，请等待更新完成后重新打开。';

function isProcessAlive(pid) {
  if (!Number.isInteger(pid) || pid <= 0) return false;
  try {
    process.kill(pid, 0);
    return true;
  } catch (error) {
    return Boolean(error && error.code === 'EPERM');
  }
}

function isUpdatingErrorMessage(text) {
  if (typeof text !== 'string') return false;
  const normalized = text.trim();
  return normalized === UPDATING_BACKEND_MESSAGE
    || normalized === UPDATING_FRIENDLY_MESSAGE
    || /^套图工作台正在(?:后台)?更新(?:[，,。！!]|$)/.test(normalized);
}

function extractBackendError(error) {
  if (!error) return '工作台后台启动失败，请重试。';
  const stderr = typeof error.stderr === 'string' ? error.stderr.trim() : '';
  const rawMessage = typeof error.message === 'string' ? error.message.trim() : String(error).trim();
  const source = stderr || rawMessage;
  if (!source) {
    if (error.killed || error.code === 'ETIMEDOUT') return '工作台后台响应超时，请稍后重试。';
    return '工作台后台启动失败，请重试。';
  }
  const lines = source.replace(/\r\n/g, '\n').split('\n');
  let lastTraceback = -1;
  for (let i = 0; i < lines.length; i++) {
    if (/^Traceback \(most recent call last\):/.test(lines[i].trim())) lastTraceback = i;
  }
  let startIndex = 0;
  if (lastTraceback >= 0) {
    startIndex = lines.length;
    for (let i = lastTraceback + 1; i < lines.length; i++) {
      const line = lines[i];
      const trimmed = line.trim();
      if (!trimmed) continue;
      if (/^\s+/.test(line) || /^File ".*", line \d+/.test(trimmed) || /^[~^]+$/.test(trimmed)) continue;
      startIndex = i;
      break;
    }
  }
  const cleanedLines = [];
  for (let i = startIndex; i < lines.length; i++) {
    const trimmed = lines[i].trim();
    if (!trimmed) continue;
    if (i === 0 && /^Command failed:/i.test(trimmed)) continue;
    if (/^Traceback \(most recent call last\):/.test(trimmed)) continue;
    if (/^File ".*", line \d+/.test(trimmed)) continue;
    if (/^During handling of the above exception/.test(trimmed)) continue;
    if (/^[~^]+$/.test(trimmed)) continue;
    cleanedLines.push(trimmed);
  }
  if (cleanedLines.length > 0) {
    const excMatch = cleanedLines[0].match(/^(?:[\w.]*(?:Error|Exception)):\s*(.+)$/);
    if (excMatch) cleanedLines[0] = excMatch[1].trim();
    const joined = cleanedLines.filter(Boolean).join('\n').trim();
    if (joined) return joined;
  }
  if (error.killed || error.code === 'ETIMEDOUT') return '工作台后台响应超时，请稍后重试。';
  if (/^Command failed:/i.test(source) || lastTraceback >= 0) return '工作台后台启动失败，请重试或查看后台日志。';
  return source;
}

function formatStartupError(error) {
  const message = extractBackendError(error);
  if (isUpdatingErrorMessage(message)) {
    return {
      updating: true,
      title: '套图工作台正在更新',
      message: UPDATING_FRIENDLY_MESSAGE
    };
  }
  return {
    updating: false,
    title: '套图工作台未能打开',
    message
  };
}

function writeUpdateMarkerFile(filePath, payload) {
  const temp = path.join(path.dirname(filePath), `.backend-update-${process.pid}-${Date.now()}-${Math.random().toString(16).slice(2)}.tmp`);
  try {
    fs.writeFileSync(temp, JSON.stringify(payload), 'utf8');
    fs.renameSync(temp, filePath);
  } finally {
    try { fs.unlinkSync(temp); } catch {}
  }
}

function hasOtherLiveOwner(filePath, allowedPids) {
  try {
    const marker = JSON.parse(fs.readFileSync(filePath, 'utf8'));
    if (typeof marker.until !== 'number' || marker.until * 1000 <= Date.now()) return false;
    if (!Number.isInteger(marker.pid) || marker.pid <= 0) return false;
    if (allowedPids.has(marker.pid)) return false;
    return isProcessAlive(marker.pid);
  } catch {
    return false;
  }
}

function writeUpdateHandoffLock(ttlSeconds = 45, phase = 'handoff', ownerPid = process.pid) {
  const payload = {until: Date.now() / 1000 + ttlSeconds, phase};
  const allowed = new Set(Number.isInteger(ownerPid) && ownerPid > 0 ? [ownerPid] : []);
  try {
    fs.mkdirSync(dataRoot, {recursive: true});
    const profileMarker = path.join(dataRoot, 'backend-update.json');
    if (!hasOtherLiveOwner(profileMarker, allowed)) writeUpdateMarkerFile(profileMarker, payload);
  } catch {}
  try {
    const exePath = app.getPath('exe');
    const exeDir = path.dirname(exePath);
    if (fs.existsSync(exePath) && fs.existsSync(exeDir)) {
      const installMarker = path.join(exeDir, '.workbench-mcp-update.json');
      if (!hasOtherLiveOwner(installMarker, allowed)) writeUpdateMarkerFile(installMarker, payload);
    }
  } catch {}
}

function bindUpdateHoldPid(pid, ttlSeconds = 600, phase = 'installer', expectedOwnerPid = process.pid) {
  if (!Number.isInteger(pid) || pid <= 0) return;
  const payload = {until: Date.now() / 1000 + ttlSeconds, pid, phase};
  const allowed = new Set([pid]);
  if (Number.isInteger(expectedOwnerPid) && expectedOwnerPid > 0) allowed.add(expectedOwnerPid);
  try {
    fs.mkdirSync(dataRoot, {recursive: true});
    const profileMarker = path.join(dataRoot, 'backend-update.json');
    if (!hasOtherLiveOwner(profileMarker, allowed)) writeUpdateMarkerFile(profileMarker, payload);
  } catch {}
  try {
    const exePath = app.getPath('exe');
    const exeDir = path.dirname(exePath);
    if (fs.existsSync(exePath) && fs.existsSync(exeDir)) {
      const installMarker = path.join(exeDir, '.workbench-mcp-update.json');
      if (!hasOtherLiveOwner(installMarker, allowed)) writeUpdateMarkerFile(installMarker, payload);
    }
  } catch {}
}

function clearUpdateMarkerFiles(ownerPid = process.pid) {
  const paths = [path.join(dataRoot, 'backend-update.json')];
  try {
    const exeDir = path.dirname(app.getPath('exe'));
    paths.push(path.join(exeDir, '.workbench-mcp-update.json'));
  } catch {}
  for (const filePath of paths) {
    try {
      const marker = JSON.parse(fs.readFileSync(filePath, 'utf8'));
      const liveOther = Number.isInteger(marker.pid) && marker.pid > 0
        && marker.pid !== ownerPid && isProcessAlive(marker.pid);
      if (liveOther && typeof marker.until === 'number' && marker.until * 1000 > Date.now()) continue;
    } catch {}
    try { fs.unlinkSync(filePath); } catch {}
  }
}

function isActiveMarker(filePath) {
  try {
    const marker = JSON.parse(fs.readFileSync(filePath, 'utf8'));
    if (typeof marker.until !== 'number') return false;
    if (marker.until * 1000 <= Date.now()) {
      try { fs.unlinkSync(filePath); } catch {}
      return false;
    }
    if (marker.pid !== undefined && marker.pid !== null) {
      if (!isProcessAlive(marker.pid)) {
        try { fs.unlinkSync(filePath); } catch {}
        return false;
      }
    }
    return true;
  } catch {
    return false;
  }
}

function isUpdateHoldActive(targetDataRoot = dataRoot) {
  try {
    const exeDir = path.dirname(app.getPath('exe'));
    const profileActive = isActiveMarker(path.join(targetDataRoot, 'backend-update.json'));
    const installActive = isActiveMarker(path.join(exeDir, '.workbench-mcp-update.json'));
    return profileActive || installActive;
  } catch {
    return false;
  }
}

function canReconnectBackend() {
  return !closing && !exiting && !installInFlight && !isUpdateHoldActive(dataRoot);
}

async function settleInFlightReconnect() {
  const inflight = reconnectPromise;
  if (!inflight) return;
  try {
    await inflight;
  } catch {}
}

async function syncWindowToOrigin(targetOrigin) {
  if (!canReconnectBackend()) return false;
  if (!window || (typeof window.isDestroyed === 'function' && window.isDestroyed())) return false;
  const currentUrl = window.webContents && typeof window.webContents.getURL === 'function'
    ? window.webContents.getURL()
    : '';
  if (isTrustedOriginUrl(currentUrl, targetOrigin)) return false;
  const nextUrl = resolveWindowTargetUrl(currentUrl, targetOrigin);
  await window.loadURL(nextUrl);
  return true;
}

function reconnectBackend(options = {}) {
  const {force = false, cooldownMs = TRAY_RECONNECT_COOLDOWN_MS} = options;
  if (!canReconnectBackend()) {
    return Promise.resolve({ok: false, skipped: true, reason: 'guarded'});
  }
  if (reconnectPromise) return reconnectPromise;
  const now = Date.now();
  if (!force && cooldownMs > 0 && lastReconnectAttemptAt > 0 && (now - lastReconnectAttemptAt) < cooldownMs) {
    return Promise.resolve({ok: false, skipped: true, throttled: true});
  }
  lastReconnectAttemptAt = now;
  reconnectPromise = (async () => {
    try {
      if (origin) {
        try {
          const progress = await api('/api/progress', undefined, 2500);
          if (!canReconnectBackend()) {
            return {ok: false, skipped: true, reason: 'guarded'};
          }
          trayPollFailures = 0;
          const nextLabel = formatTrayStatus(progress);
          if (nextLabel !== trayStatusLabel) {
            trayStatusLabel = nextLabel;
            updateTrayMenu();
          }
          const switched = await syncWindowToOrigin(origin);
          return {ok: true, reconnected: false, origin, switched};
        } catch (probeError) {
          if (probeError && typeof probeError.statusCode === 'number') {
            return {ok: false, reachable: true, statusCode: probeError.statusCode};
          }
        }
      }
      if (!canReconnectBackend()) {
        return {ok: false, skipped: true, reason: 'guarded'};
      }
      backendStartAttempted = true;
      const nextBackend = await backendCommand(['--data-root', dataRoot, '--version', app.getVersion()]);
      if (nextBackend && nextBackend.url) {
        const oldOrigin = origin;
        if (oldOrigin && oldOrigin !== nextBackend.url) previousOrigin = oldOrigin;
        backend = nextBackend;
        origin = nextBackend.url;
      }
      if (exiting || closing) {
        return {ok: false, skipped: true, reason: 'closing', origin: nextBackend && nextBackend.url ? nextBackend.url : ''};
      }
      if (installInFlight || isUpdateHoldActive(dataRoot)) {
        return {ok: false, skipped: true, reason: 'updating', origin: nextBackend && nextBackend.url ? nextBackend.url : ''};
      }
      if (!nextBackend || !nextBackend.url) {
        return {ok: false, error: '后台地址无效'};
      }
      try {
        fs.writeFileSync(path.join(dataRoot, 'desktop-status.json'), JSON.stringify({
          desktop_pid: process.pid,
          backend_pid: backend.pid,
          url: origin,
          instance_id: backend.instanceId
        }));
      } catch {}
      const switched = await syncWindowToOrigin(origin);
      try {
        const progress = await api('/api/progress', undefined, 2500);
        trayPollFailures = 0;
        const nextLabel = formatTrayStatus(progress);
        if (nextLabel !== trayStatusLabel) {
          trayStatusLabel = nextLabel;
          updateTrayMenu();
        }
      } catch {}
      return {ok: true, reconnected: true, origin, switched};
    } catch (error) {
      return {ok: false, error: extractBackendError(error)};
    } finally {
      reconnectPromise = null;
    }
  })();
  return reconnectPromise;
}

function createTrayIcon() {
  const iconPath = path.join(__dirname, 'app.ico');
  try {
    if (fs.existsSync(iconPath)) {
      const image = nativeImage.createFromPath(iconPath);
      if (image && !image.isEmpty()) return image;
    }
  } catch {}
  return nativeImage.createEmpty();
}

function showMainWindow() {
  if (!window || window.isDestroyed()) return;
  if (window.isMinimized()) window.restore();
  if (!window.isVisible()) window.show();
  if (typeof window.moveTop === 'function') window.moveTop();
  window.focus();
}

function buildTrayMenu() {
  return Menu.buildFromTemplate([
    {label: '显示套图工作台', click: () => showMainWindow()},
    {label: trayStatusLabel, enabled: false},
    {type: 'separator'},
    {label: '保存进度并彻底退出', click: () => { quitApplication().catch(() => {}); }}
  ]);
}

function updateTrayMenu() {
  if (!tray || tray.isDestroyed()) return;
  try {
    tray.setToolTip(`套图工作台 v${app.getVersion()} - ${trayStatusLabel}`);
    tray.setContextMenu(buildTrayMenu());
  } catch {}
}

function destroyTray() {
  if (trayTimer) {
    clearInterval(trayTimer);
    trayTimer = null;
  }
  if (tray && !tray.isDestroyed()) {
    try { tray.destroy(); } catch {}
  }
  tray = null;
}

async function refreshTrayStatus() {
  if (trayPolling || closing || exiting) return;
  if (!installInFlight && isUpdateHoldActive(dataRoot)) {
    quitApplication({skipConfirm: true}).catch(() => {});
    return;
  }
  if (!origin || !tray || tray.isDestroyed()) return;
  let shouldAutoReconnect = false;
  trayPolling = true;
  try {
    const progress = await api('/api/progress', undefined, 3000);
    trayPollFailures = 0;
    const nextLabel = formatTrayStatus(progress);
    if (nextLabel !== trayStatusLabel) {
      trayStatusLabel = nextLabel;
      updateTrayMenu();
    }
  } catch (error) {
    trayPollFailures += 1;
    if (trayPollFailures >= 2) {
      if (trayStatusLabel !== '状态：后台未连接') {
        trayStatusLabel = '状态：后台未连接';
        updateTrayMenu();
      }
      if (!error || typeof error.statusCode !== 'number') {
        shouldAutoReconnect = true;
      }
    }
  } finally {
    trayPolling = false;
  }
  if (shouldAutoReconnect && canReconnectBackend()) {
    reconnectBackend({cooldownMs: TRAY_RECONNECT_COOLDOWN_MS, reason: 'tray-poll'}).catch(() => {});
  }
}

function setupTray() {
  if (tray && !tray.isDestroyed()) return;
  try {
    tray = new Tray(createTrayIcon());
    tray.on('click', () => showMainWindow());
    tray.on('double-click', () => showMainWindow());
    updateTrayMenu();
  } catch {
    tray = null;
  }
}

function startTrayPolling() {
  if (trayTimer) return;
  refreshTrayStatus().catch(() => {});
  trayTimer = setInterval(() => { refreshTrayStatus().catch(() => {}); }, 4000);
  if (typeof trayTimer.unref === 'function') trayTimer.unref();
}

function hideToTray() {
  if (!window || window.isDestroyed()) return;
  window.hide();
  refreshTrayStatus().catch(() => {});
  if (!trayNotified && tray && !tray.isDestroyed() && typeof tray.displayBalloon === 'function') {
    trayNotified = true;
    try {
      tray.displayBalloon({
        iconType: 'info',
        title: '套图工作台已最小化到托盘',
        content: '程序正在系统托盘继续运行。点击右下角图标可恢复窗口，右键可保存进度并彻底退出。'
      });
    } catch {}
  }
}

async function stopBackend(forUpdate=false) {
  await settleInFlightReconnect();
  if (!forUpdate && !backend && !backendStartAttempted) return;
  if(window&&!window.isDestroyed())window.setTitle('正在保存套图进度，请稍候…');
  const extra=forUpdate?['--for-update','--update-pid',String(process.pid),'--update-ttl','600','--update-phase','stopping']:[];
  await backendCommand(['--data-root',dataRoot,'--stop',...extra],305000);
  backend=null;
  backendStartAttempted=false;
}

async function quitApplication(options = {}) {
  const {skipConfirm = false, fromBeforeQuit = false} = options;
  if (exiting || closing || installInFlight) return {ok: false, busy: true};
  closing = true;
  try {
    await settleInFlightReconnect();
    if (!skipConfirm && origin) {
      let snapshot = null;
      try {
        snapshot = await api('/api/progress', undefined, 2500);
      } catch (err) {
        if (err && err.statusCode === 404) {
          snapshot = await api('/api/state', undefined, 2500).catch(() => null);
        }
      }
      if (hasActiveWork(snapshot)) {
        showMainWindow();
        const parent = window && !window.isDestroyed() ? window : undefined;
        const result = await dialog.showMessageBox(parent, {
          type: 'question',
          title: '保存进度并彻底退出',
          message: '当前还有套图或上传任务正在运行，是否保存进度并彻底退出？',
          detail: '确认后将停止后台任务并保存当前批次进度，然后完全退出套图工作台。',
          buttons: ['保存并退出', '取消'],
          defaultId: 1,
          cancelId: 1
        });
        if (result.response !== 0) {
          closing = false;
          reconnectBackend({force: true, reason: 'quit-canceled'}).catch(() => {});
          return {ok: false, canceled: true};
        }
      }
    }
    trayStatusLabel = '状态：正在保存进度并退出…';
    updateTrayMenu();
    await stopBackend(false);
    destroyTray();
    exiting = true;
    if (window && !window.isDestroyed()) window.destroy();
    app.quit();
    return {ok: true};
  } catch (error) {
    closing = false;
    if (window && !window.isDestroyed()) {
      window.setTitle('套图工作台 v' + app.getVersion());
    }
    trayStatusLabel = '状态：空闲';
    trayPollFailures = 0;
    updateTrayMenu();
    refreshTrayStatus().catch(() => {});
    reconnectBackend({force: true, reason: 'quit-rollback'}).catch(() => {});
    if (fromBeforeQuit || !skipConfirm) {
      dialog.showErrorBox('工作台后台仍在运行', error.message || String(error));
    }
    throw error;
  }
}

function seedData() {
  fs.mkdirSync(dataRoot,{recursive:true});
  const marker=path.join(dataRoot,'desktop-seeded.json');
  if(fs.existsSync(marker))return;
  const seed=path.join(__dirname,'seed');
  if(fs.existsSync(seed)) {
    for(const name of ['templates.json','thumbs']) {
      const source=path.join(seed,name),target=path.join(dataRoot,name);
      if(fs.existsSync(source)&&!fs.existsSync(target))fs.cpSync(source,target,{recursive:true});
    }
  }
  fs.writeFileSync(marker,JSON.stringify({version:app.getVersion()}));
}

async function backendCommand(args,timeout=50000) {
  const pythonRoot=path.join(__dirname,'python');
  const executable=path.join(pythonRoot,'runtime','python.exe');
  const script=path.join(__dirname,'workbench','backend_process.py');
  try {
    const result=await runFile(executable,['-I','-X','utf8','-B',script,...args],{
      cwd:__dirname,windowsHide:true,timeout,
      env:{...process.env,MOCKUP_NODE:process.execPath,MOCKUP_RUNTIME_ROOT:pythonRoot,PYTHONIOENCODING:'utf-8'}
    });
    return JSON.parse(result.stdout);
  } catch(error) {
    const clean=new Error(extractBackendError(error));
    clean.code=error&&error.code;
    clean.stderr=error&&error.stderr;
    throw clean;
  }
}

if (!app.requestSingleInstanceLock()) app.quit();
else {
  app.on('second-instance',()=>showMainWindow());
  app.whenReady().then(async()=>{
    if(fs.existsSync(path.join(path.dirname(app.getPath('exe')),'.workbench-update.json')))throw new Error('上次更新尚未完成。请关闭软件，重新运行安装包，恢复完成后再打开。');
    if(!explicitData){
      dataRoot=(await backendCommand(['--resolve-data-root'])).dataRoot;
      fs.mkdirSync(dataRoot,{recursive:true});
      app.setPath('userData',dataRoot);
    }
    seedData();Menu.setApplicationMenu(null);
    updater=new Updater({dataRoot,version:app.getVersion(),publicKey:fs.readFileSync(path.join(__dirname,'update-public-key.pem'),'utf8'),onChange:state=>{if(window&&!window.isDestroyed())window.webContents.send('update-state',state)}});
    const area=screen.getPrimaryDisplay().workAreaSize;
    window=new BrowserWindow({width:Math.min(1520,area.width),height:Math.min(960,area.height),minWidth:1060,minHeight:700,
      title:'套图工作台 v'+app.getVersion(),frame:false,show:false,backgroundColor:'#f3f8fe',icon:path.join(__dirname,'app.ico'),
      webPreferences:{preload:path.join(__dirname,'preload.cjs'),nodeIntegration:false,contextIsolation:true,sandbox:true}});
    window.webContents.setWindowOpenHandler(({url})=>{
      if(isTrustedOriginUrl(window.webContents.getURL(),origin) && /^https:\/\/images\.htcerp\.app\/asset\/v2\/[a-f0-9]{32}\.jpg$/.test(url))
        shell.openExternal(url).catch(()=>dialog.showErrorBox('打开图片链接失败','请从本批 Excel 中复制图片链接。'));
      return {action:'deny'};
    });
    window.on('page-title-updated',event=>event.preventDefault());
    window.webContents.session.setPermissionRequestHandler((_contents,_permission,callback)=>callback(false));
    window.webContents.on('will-navigate',(event,url)=>{if(!isTrustedOriginUrl(url,origin))event.preventDefault()});
    window.on('close',event=>{
      if(exiting)return;
      event.preventDefault();
      if(closing||installInFlight)return;
      const updateHold=isUpdateHoldActive();
      if(quitOnClose||updateHold||!tray||tray.isDestroyed()){
        quitApplication({skipConfirm:updateHold}).catch(()=>{});
        return;
      }
      hideToTray();
    });
    const windowState=()=>({maximized:window.isMaximized(),minimized:window.isMinimized(),version:app.getVersion()});
    for(const name of ['maximize','unmaximize','minimize','restore'])window.on(name,()=>{if(window&&!window.isDestroyed())window.webContents.send('window-state',windowState())});
    ipcMain.handle('window-state',event=>{trusted(event);return windowState()});
    ipcMain.handle('window-action',(event,action)=>{
      trusted(event);
      if(action==='minimize')window.minimize();
      else if(action==='maximize'){if(window.isMaximized())window.unmaximize();else window.maximize()}
      else if(action==='close')window.close();
      else throw new Error('未知窗口操作');
    });
    ipcMain.handle('window-quit',event=>{trusted(event);return quitApplication()});
    ipcMain.handle('choose',async(event,kind)=>{
      trusted(event);
      if(!['folder','psd','image','images'].includes(kind))throw new Error('选择类型无效');
      const config=kind==='folder'?{title:'选择文件夹',properties:['openDirectory','createDirectory']}:
        kind==='psd'?{title:'选择 PSD 模板',properties:['openFile','multiSelections'],filters:[{name:'Photoshop',extensions:['psd','psb']}]}:
        {title:'选择印花图片',properties:kind==='images'?['openFile','multiSelections']:['openFile'],filters:[{name:'图片',extensions:['png','jpg','jpeg','tif','tiff','webp','bmp']}]};
      const result=await dialog.showOpenDialog(window,config);
      return {paths:result.canceled?[]:result.filePaths};
    });
    ipcMain.handle('open-output',async(event,folder)=>{trusted(event);return api('/api/open-output',{path:folder})});
    ipcMain.handle('backend-reconnect',event=>{trusted(event,{allowPreviousOrigin:true});return reconnectBackend({cooldownMs:RENDERER_RECONNECT_COOLDOWN_MS,reason:'renderer'})});
    ipcMain.handle('update-state',event=>{trusted(event);return updater.state});
    ipcMain.handle('update-check',event=>{trusted(event);return updater.check(true)});
    ipcMain.handle('update-download',async event=>{trusted(event);await updater.download();if(updater.state.status==='ready')await installUpdate();return updater.state});
    ipcMain.handle('update-cancel',event=>{trusted(event);updater.cancel()});
    ipcMain.handle('update-install',event=>{trusted(event);return installUpdate()});
    backendStartAttempted=true;
    backend=await backendCommand(['--data-root',dataRoot,'--version',app.getVersion()]);
    if(exiting||closing){
      await stopBackend(false).catch(()=>{});
      return;
    }
    origin=backend.url;
    fs.writeFileSync(path.join(dataRoot,'desktop-status.json'),JSON.stringify({desktop_pid:process.pid,backend_pid:backend.pid,url:origin,instance_id:backend.instanceId}));
    setupTray();
    startTrayPolling();
    await window.loadURL(origin+'/');
    if(exiting||closing||window.isDestroyed())return;
    if(!process.argv.includes('--start-hidden'))window.show();
    setTimeout(()=>{if(!closing&&!exiting)updater.check(false)},5000);
  }).catch(async error=>{
    destroyTray();
    const formatted=formatStartupError(error);
    if(!formatted.updating)await stopBackend(false).catch(()=>{});
    if(!exiting){
      if(formatted.updating){
        await dialog.showMessageBox(undefined,{type:'info',title:formatted.title,message:formatted.message,buttons:['知道了']}).catch(()=>{});
      }else{
        dialog.showErrorBox(formatted.title,formatted.message);
      }
    }
    exiting=true;app.quit();
  });
  app.on('window-all-closed',()=>{if(exiting)app.quit()});
  app.on('before-quit',event=>{
    if(exiting)return;
    event.preventDefault();
    if(closing||installInFlight)return;
    quitApplication({fromBeforeQuit:true,skipConfirm:isUpdateHoldActive()}).catch(()=>{});
  });
  app.on('will-quit',()=>{destroyTray()});
}

module.exports={extractBackendError,formatStartupError,isUpdatingErrorMessage,isProcessAlive,isActiveMarker,isUpdateHoldActive,isTrustedOriginUrl,resolveWindowTargetUrl,isBackendOfflineError,hasPendingQueueJobs,reconnectBackend,writeUpdateHandoffLock,bindUpdateHoldPid,clearUpdateMarkerFiles};

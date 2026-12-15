'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const {EventEmitter} = require('node:events');
const fs = require('node:fs');
const http = require('node:http');
const Module = require('node:module');
const os = require('node:os');
const path = require('node:path');
const vm = require('node:vm');

const DESKTOP_DIR = __dirname;
const MAIN_PATH = path.join(DESKTOP_DIR, 'main.cjs');
const PRELOAD_PATH = path.join(DESKTOP_DIR, 'preload.cjs');
const APP_JS_PATH = path.join(DESKTOP_DIR, '../web/app.js');
const PACKAGE_VERSION = JSON.parse(fs.readFileSync(path.join(DESKTOP_DIR, 'package.json'), 'utf8')).version;

const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));

async function waitFor(fn, timeoutMs = 5000, intervalMs = 15, label = 'condition') {
  const deadline = Date.now() + timeoutMs;
  for (;;) {
    const value = await fn();
    if (value) return value;
    if (Date.now() >= deadline) throw new Error(`Timed out waiting for ${label}`);
    await sleep(intervalMs);
  }
}

async function startStubServer(handler) {
  const server = http.createServer((req, res) => {
    if (handler) return handler(req, res);
    res.setHeader('Content-Type', 'application/json');
    res.end(JSON.stringify({task: {status: 'idle'}, nasTransfers: false, cloudTransfers: false, nasCleanups: 0}));
  });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  const url = `http://127.0.0.1:${server.address().port}`;
  return {
    server,
    url,
    close: () => new Promise(resolve => {
      if (typeof server.closeAllConnections === 'function') server.closeAllConnections();
      server.close(() => resolve());
    })
  };
}

function runMockMain({
  onBackendStart,
  onSpawn = null,
  stopDelayMs = 10,
  stopError = null,
  updaterOverride = null,
  dataDir
}) {
  const events = [];
  const ipcHandlers = new Map();
  const appEmitter = new EventEmitter();
  let userDataPath = dataDir;

  const app = Object.assign(appEmitter, {
    setName() {},
    setAppUserModelId() {},
    commandLine: {appendSwitch() {}},
    setPath(name, value) { if (name === 'userData') userDataPath = value; },
    getPath(name) {
      if (name === 'userData') return userDataPath;
      if (name === 'exe') return path.join(dataDir, 'fake-install', '套图工作台.exe');
      return dataDir;
    },
    getVersion() { return PACKAGE_VERSION; },
    requestSingleInstanceLock() { return true; },
    whenReady() { return Promise.resolve(); },
    quit() {
      events.push('app.quit');
      const beforeEvent = {defaultPrevented: false, preventDefault() { this.defaultPrevented = true; }};
      appEmitter.emit('before-quit', beforeEvent);
      if (!beforeEvent.defaultPrevented) {
        appEmitter.emit('will-quit', {preventDefault() {}});
      }
    }
  });

  const windows = [];
  class FakeBrowserWindow extends EventEmitter {
    constructor(opts) {
      super();
      this._visible = Boolean(opts.show);
      this._minimized = false;
      this._maximized = false;
      this._destroyed = false;
      this._url = '';
      this.loadedUrls = [];
      this.title = opts.title || '';
      this.webContents = Object.assign(new EventEmitter(), {
        setWindowOpenHandler() {},
        getURL: () => this._url,
        send() {},
        session: {setPermissionRequestHandler() {}}
      });
      windows.push(this);
    }
    async loadURL(url) {
      this._url = url;
      this.loadedUrls.push(url);
      events.push(`window.loadURL:${url}`);
    }
    show() { this._visible = true; }
    hide() { this._visible = false; }
    moveTop() {}
    focus() {}
    minimize() { this._minimized = true; }
    maximize() { this._maximized = true; }
    unmaximize() { this._maximized = false; }
    restore() { this._minimized = false; }
    isMinimized() { return this._minimized; }
    isMaximized() { return this._maximized; }
    isVisible() { return this._visible; }
    isDestroyed() { return this._destroyed; }
    setTitle(value) { this.title = value; }
    close() {
      const event = {defaultPrevented: false, preventDefault() { this.defaultPrevented = true; }};
      this.emit('close', event);
      if (!event.defaultPrevented) {
        this._destroyed = true;
        appEmitter.emit('window-all-closed');
      }
      return event;
    }
    destroy() { this._destroyed = true; }
  }

  const trays = [];
  class FakeTray extends EventEmitter {
    constructor() {
      super();
      this.toolTip = '';
      this.contextMenu = null;
      this._destroyed = false;
      trays.push(this);
    }
    setToolTip(tip) { this.toolTip = tip; }
    setContextMenu(menu) { this.contextMenu = menu; }
    displayBalloon() {}
    isDestroyed() { return this._destroyed; }
    destroy() { this._destroyed = true; }
  }

  const dialog = {
    async showMessageBox() { return {response: 0}; },
    async showOpenDialog() { return {canceled: true, filePaths: []}; },
    showErrorBox() {}
  };
  const Menu = {
    setApplicationMenu() {},
    buildFromTemplate(template) { return {items: template}; }
  };
  const nativeImage = {
    createFromPath() { return {isEmpty: () => false}; },
    createEmpty() { return {isEmpty: () => true}; }
  };
  const ipcMain = {
    handle(channel, handler) { ipcHandlers.set(channel, handler); }
  };
  const fakeElectron = {
    app,
    BrowserWindow: FakeBrowserWindow,
    ipcMain,
    dialog,
    Menu,
    Tray: FakeTray,
    nativeImage,
    screen: {getPrimaryDisplay: () => ({workAreaSize: {width: 1920, height: 1080}})},
    shell: {openExternal: async () => {}}
  };

  const startCalls = [];
  const stopCalls = [];
  const fakeChildProcess = {
    spawn(...args) {
      if (onSpawn) return onSpawn(...args);
      throw new Error('unexpected spawn');
    },
    execFile(_exe, args, _opts, callback) {
      const cb = typeof _opts === 'function' ? _opts : callback;
      if (args.includes('--stop')) {
        stopCalls.push(args);
        events.push('backend.stop.start');
        setTimeout(() => {
          const err = typeof stopError === 'function' ? stopError() : stopError;
          events.push(err ? 'backend.stop.error' : 'backend.stop.done');
          if (err) cb(err);
          else cb(null, {stdout: JSON.stringify({ok: true}), stderr: ''});
        }, stopDelayMs);
      } else if (args.includes('--resolve-data-root')) {
        cb(null, {stdout: JSON.stringify({dataRoot: dataDir}), stderr: ''});
      } else {
        const callIndex = startCalls.length + 1;
        startCalls.push(args);
        events.push(`backend.start.${callIndex}.begin`);
        Promise.resolve(onBackendStart(callIndex, args)).then(
          payload => {
            events.push(`backend.start.${callIndex}.done`);
            cb(null, {stdout: JSON.stringify(payload), stderr: ''});
          },
          err => {
            events.push(`backend.start.${callIndex}.error`);
            cb(err);
          }
        );
      }
    }
  };

  const originalLoad = Module._load;
  const originalArgv = process.argv;
  process.argv = ['electron.exe', MAIN_PATH, `--data-dir=${dataDir}`];
  delete require.cache[MAIN_PATH];
  Module._load = function patched(request, parent, isMain) {
    if (request === 'electron') return fakeElectron;
    if (request === 'node:child_process' && parent && parent.filename === MAIN_PATH) return fakeChildProcess;
    if (updaterOverride && request === './updater.cjs' && parent && parent.filename === MAIN_PATH) return {Updater: updaterOverride};
    return originalLoad.call(this, request, parent, isMain);
  };
  let mainExports;
  try {
    mainExports = require(MAIN_PATH);
  } finally {
    Module._load = originalLoad;
    process.argv = originalArgv;
    delete require.cache[MAIN_PATH];
  }

  return {
    app,
    windows,
    trays,
    ipcHandlers,
    events,
    startCalls,
    stopCalls,
    mainExports,
    trustedEvent(frameUrl) {
      const win = windows[0];
      return {sender: win.webContents, senderFrame: {url: frameUrl || win.webContents.getURL()}};
    },
    async cleanup() {
      if (trays[0] && !trays[0].isDestroyed()) trays[0].destroy();
    }
  };
}

test('preload exposes window.desktop.reconnectBackend invoking backend-reconnect IPC', async () => {
  const invoked = [];
  let exposed = null;
  const fakeElectron = {
    contextBridge: {exposeInMainWorld(key, value) { exposed = {key, value}; }},
    ipcRenderer: {
      invoke(channel, ...args) { invoked.push({channel, args}); return Promise.resolve({ok: true}); },
      on() {},
      removeListener() {}
    }
  };
  const originalLoad = Module._load;
  delete require.cache[PRELOAD_PATH];
  Module._load = function patched(request, parent, isMain) {
    if (request === 'electron') return fakeElectron;
    return originalLoad.call(this, request, parent, isMain);
  };
  try {
    require(PRELOAD_PATH);
  } finally {
    Module._load = originalLoad;
    delete require.cache[PRELOAD_PATH];
  }

  assert.equal(exposed.key, 'desktop');
  assert.equal(typeof exposed.value.reconnectBackend, 'function');
  await exposed.value.reconnectBackend();
  assert.deepEqual(invoked, [{channel: 'backend-reconnect', args: []}]);
});

test('single-flight reconnectBackend starts backend once, switches window URL preserving path/hash, and respects cooldown', async () => {
  const srv1 = await startStubServer();
  const srv2 = await startStubServer();
  const dataDir = fs.mkdtempSync(path.join(os.tmpdir(), 'taotu-reconnect-sf-'));
  let releaseSecondStart;
  const secondStartGate = new Promise(resolve => { releaseSecondStart = resolve; });

  const mock = runMockMain({
    dataDir,
    onBackendStart: async (callIndex) => {
      if (callIndex === 1) return {url: srv1.url, pid: 1001, instanceId: '1'.repeat(32)};
      await secondStartGate;
      return {url: srv2.url, pid: 1002, instanceId: '2'.repeat(32)};
    }
  });

  try {
    await waitFor(() => mock.windows[0] && mock.windows[0].webContents.getURL() === srv1.url + '/', 5000, 15, 'initial load');
    const win = mock.windows[0];
    // Simulate user currently viewing a hash route on old origin.
    win._url = srv1.url + '/#queue';
    assert.equal(mock.startCalls.length, 1);

    // Kill backend 1 so probes hit ECONNREFUSED.
    await srv1.close();

    // Launch 3 concurrent reconnect requests (IPC + direct).
    const ipcHandler = mock.ipcHandlers.get('backend-reconnect');
    const p1 = ipcHandler(mock.trustedEvent(srv1.url + '/#queue'));
    const p2 = mock.mainExports.reconnectBackend({cooldownMs: 5000});
    const p3 = ipcHandler(mock.trustedEvent(srv1.url + '/#queue'));

    await waitFor(() => mock.startCalls.length === 2, 3000, 15, 'single backend start in flight');
    releaseSecondStart();
    const [r1, r2, r3] = await Promise.all([p1, p2, p3]);
    assert.equal(mock.startCalls.length, 2, 'concurrent reconnect calls must only spawn backend once');
    assert.equal(r1.ok, true);
    assert.equal(r1.reconnected, true);
    assert.equal(r1.origin, srv2.url);
    assert.deepEqual(r2, r1);
    assert.deepEqual(r3, r1);
    assert.equal(win.webContents.getURL(), srv2.url + '/#queue', 'window must switch to new origin preserving path/hash');

    const status = JSON.parse(fs.readFileSync(path.join(dataDir, 'desktop-status.json'), 'utf8'));
    assert.equal(status.url, srv2.url);
    assert.equal(status.backend_pid, 1002);

    // Immediate non-forced reconnect within cooldown is throttled.
    const throttled = await mock.mainExports.reconnectBackend({cooldownMs: 60000});
    assert.equal(throttled.skipped, true);
    assert.equal(throttled.throttled, true);
    assert.equal(mock.startCalls.length, 2);

    // Reject untrusted foreign origins on backend-reconnect IPC.
    assert.throws(() => ipcHandler(mock.trustedEvent('http://evil.example/')), /操作来源无效/);
  } finally {
    await mock.cleanup();
    await srv1.close();
    await srv2.close();
    fs.rmSync(dataDir, {recursive: true, force: true});
  }
});

test('reconnectBackend strictly skips reviving backend when update hold, installInFlight, closing, or exiting is active', async () => {
  const srv = await startStubServer();
  const dataDir = fs.mkdtempSync(path.join(os.tmpdir(), 'taotu-reconnect-guard-'));
  let releaseVerify;
  const verifyGate = new Promise(resolve => { releaseVerify = resolve; });

  class StubUpdater {
    constructor() { this.busy = false; this.state = {status: 'ready'}; }
    check() { return this.state; }
    set(next) { this.state = next; }
    async verifiedInstaller() { await verifyGate; throw new Error('stop before spawn'); }
  }

  let releaseStop;
  const stopGate = new Promise(resolve => { releaseStop = resolve; });
  const mock = runMockMain({
    dataDir,
    updaterOverride: StubUpdater,
    stopDelayMs: 10,
    onBackendStart: async (callIndex) => ({url: srv.url, pid: 2000 + callIndex, instanceId: 'a'.repeat(32)})
  });

  try {
    await waitFor(() => mock.windows[0] && mock.windows[0].webContents.getURL() === srv.url + '/', 5000, 15, 'loaded');
    await srv.close();

    // 1. Active update hold lock (backend-update.json) blocks reconnect.
    const lockPath = path.join(dataDir, 'backend-update.json');
    fs.writeFileSync(lockPath, JSON.stringify({until: Date.now() / 1000 + 300, phase: 'installer'}), 'utf8');
    const heldRes = await mock.mainExports.reconnectBackend({force: true});
    assert.equal(heldRes.skipped, true);
    assert.equal(mock.startCalls.length, 1, 'active update lock must block backend revival');
    fs.unlinkSync(lockPath);

    // 2. installInFlight blocks reconnect.
    const installPromise = mock.ipcHandlers.get('update-install')(mock.trustedEvent());
    const inFlightRes = await mock.mainExports.reconnectBackend({force: true});
    assert.equal(inFlightRes.skipped, true);
    assert.equal(mock.startCalls.length, 1, 'installInFlight must block backend revival');
    // Also restore update lock before releasing verify so installUpdate's fallback reconnect doesn't revive during this assertion.
    fs.writeFileSync(lockPath, JSON.stringify({until: Date.now() / 1000 + 300, phase: 'handoff'}), 'utf8');
    releaseVerify();
    await installPromise;
    await sleep(30);
    assert.equal(mock.startCalls.length, 1);
    fs.unlinkSync(lockPath);

    // 3. closing / exiting blocks reconnect.
    const quitPromise = mock.ipcHandlers.get('window-quit')(mock.trustedEvent());
    const closingRes = await mock.mainExports.reconnectBackend({force: true});
    assert.equal(closingRes.skipped, true);
    await quitPromise;
    const exitingRes = await mock.mainExports.reconnectBackend({force: true});
    assert.equal(exitingRes.skipped, true);
    assert.equal(mock.startCalls.length, 1, 'closing and exiting must strictly prevent backend revival');
    releaseStop();
  } finally {
    await mock.cleanup();
    await srv.close();
    fs.rmSync(dataDir, {recursive: true, force: true});
  }
});

test('tray polling auto-heals after 2 consecutive connection failures and quitApplication error rollback revives dead backend', async () => {
  const srv1 = await startStubServer();
  const srv2 = await startStubServer();
  const srv3 = await startStubServer();
  const dataDir = fs.mkdtempSync(path.join(os.tmpdir(), 'taotu-reconnect-tray-'));
  let failStop = true;

  const mock = runMockMain({
    dataDir,
    stopDelayMs: 10,
    stopError: () => (failStop ? new Error('stop failed') : null),
    onBackendStart: async (callIndex) => {
      if (callIndex === 1) return {url: srv1.url, pid: 3001, instanceId: 'a'.repeat(32)};
      if (callIndex === 2) return {url: srv2.url, pid: 3002, instanceId: 'b'.repeat(32)};
      return {url: srv3.url, pid: 3003, instanceId: 'c'.repeat(32)};
    }
  });

  try {
    await waitFor(() => mock.windows[0] && mock.windows[0].webContents.getURL() === srv1.url + '/', 5000, 15, 'srv1 loaded');
    const win = mock.windows[0];

    // Kill srv1, trigger 2 tray polls via hideToTray (win.close()).
    await srv1.close();
    win.close();
    await sleep(60);
    assert.equal(mock.startCalls.length, 1, 'single failure must not trigger tray auto-reconnect yet');
    win.close();
    await waitFor(() => win.webContents.getURL() === srv2.url + '/', 5000, 20, 'tray auto-healed to srv2');
    assert.equal(mock.startCalls.length, 2);
    assert.equal(mock.trays[0].contextMenu.items[1].label, '状态：空闲');

    // Kill srv2 and trigger quitApplication with stopError -> rollback must revive backend to srv3!
    await srv2.close();
    await assert.rejects(() => mock.ipcHandlers.get('window-quit')(mock.trustedEvent()), /stop failed/);
    await waitFor(() => win.webContents.getURL() === srv3.url + '/', 5000, 20, 'quit rollback revived srv3');
    assert.equal(mock.startCalls.length, 3);

    // Clean quit on srv3 succeeds.
    failStop = false;
    const quitRes = await mock.ipcHandlers.get('window-quit')(mock.trustedEvent());
    assert.deepEqual(quitRes, {ok: true});
  } finally {
    await mock.cleanup();
    await srv1.close();
    await srv2.close();
    await srv3.close();
    fs.rmSync(dataDir, {recursive: true, force: true});
  }
});

test('frontend app.js throttles desktop reconnectBackend on Failed to fetch and is safe without window.desktop', async () => {
  function bootApp({withDesktop = true} = {}) {
    let fakeNow = 1_700_000_000_000;
    let reconnectCalls = 0;
    const element = {
      innerHTML: '',
      textContent: '',
      addEventListener() {},
      querySelector() { return null; },
      querySelectorAll() { return []; },
      classList: {toggle() {}, add() {}, remove() {}},
      dataset: {},
      style: {},
      matches() { return false; },
      hasAttribute() { return false; },
      setAttribute() {},
      focus() {}
    };
    const winObj = {
      addEventListener() {},
      workbenchUpdateInstalling: false
    };
    if (withDesktop) {
      winObj.desktop = {
        reconnectBackend: () => {
          reconnectCalls++;
          return Promise.resolve({ok: true});
        }
      };
    }
    const sandbox = {
      console,
      structuredClone,
      JSON,
      Map,
      Set,
      Promise,
      Date: {now: () => fakeNow},
      Number,
      Math,
      Boolean,
      String,
      Array,
      TypeError,
      Error,
      Uint8ClampedArray,
      AbortController,
      AbortSignal,
      window: winObj,
      document: {
        addEventListener() {},
        querySelector() { return element; },
        querySelectorAll() { return []; },
        activeElement: null
      },
      setTimeout() { return 1; },
      clearTimeout() {},
      Image: class {},
      fetch() { return Promise.reject(new TypeError('Failed to fetch')); }
    };
    const ctx = vm.createContext(sandbox);
    const appSource = fs.readFileSync(APP_JS_PATH, 'utf8').replace(/^import \{([\w, ]+)\} from '(\.\/[\w-]+\.js)';\r?$/gm, (_line, names, mod) => {
      const source = fs.readFileSync(path.resolve(path.dirname(APP_JS_PATH), mod), 'utf8')
        .replace(/^import \{splitNotice\} from '\.\/nas-export\.js';\r?$/m, '')
        .replace(/^export (?=function |const )/gm, '');
      return 'const {' + names + '}=(()=>{' + source + ';return {' + names + '};})();';
    });
    vm.runInContext(appSource.replace(/\npoll\(\);\r?\n/, '\n'), ctx);
    vm.runInContext('renderShell=()=>{}; paintServiceStatus=()=>{}; updateLocks=()=>{};', ctx);
    return {
      ctx,
      winObj,
      advance: ms => { fakeNow += ms; },
      getReconnectCalls: () => reconnectCalls,
      run: code => vm.runInContext(code, ctx)
    };
  }

  // Desktop mode: triggers reconnectBackend on Failed to fetch with 4s throttle.
  const desktop = bootApp({withDesktop: true});
  await desktop.run('refresh()');
  await sleep(10);
  assert.equal(desktop.getReconnectCalls(), 1, 'first Failed to fetch must invoke desktop.reconnectBackend');

  // Within cooldown (1s later): throttled.
  desktop.advance(1000);
  await desktop.run('refresh()');
  await sleep(10);
  assert.equal(desktop.getReconnectCalls(), 1, 'second failure within cooldown must be throttled');

  // Past cooldown (4s later): triggers again.
  desktop.advance(4000);
  await desktop.run('refresh()');
  await sleep(10);
  assert.equal(desktop.getReconnectCalls(), 2, 'failure after cooldown must trigger reconnect again');

  // While update is installing: must not call reconnect.
  desktop.advance(5000);
  desktop.winObj.workbenchUpdateInstalling = true;
  await desktop.run('refresh()');
  await sleep(10);
  assert.equal(desktop.getReconnectCalls(), 2, 'must skip reconnect while workbenchUpdateInstalling is true');
  desktop.winObj.workbenchUpdateInstalling = false;

  // HTTP 500 (server alive) must not trigger reconnect.
  desktop.advance(5000);
  desktop.ctx.fetch = async () => ({ok: false, status: 500, json: async () => ({error: 'internal error'})});
  await desktop.run('refresh()');
  await sleep(10);
  assert.equal(desktop.getReconnectCalls(), 2, 'HTTP status error must not trigger backend reconnect');

  // Standalone browser mode (no window.desktop): safe no-op without throwing.
  const web = bootApp({withDesktop: false});
  await assert.doesNotReject(() => web.run('refresh()'));
  assert.equal(web.getReconnectCalls(), 0);
});

test('quitApplication waits for in-flight reconnectBackend before stopBackend, syncs origin, and never reloads window', async () => {
  const srv1 = await startStubServer();
  const srv2Routes = [];
  const srv2 = await startStubServer((req, res) => {
    srv2Routes.push(req.url);
    res.setHeader('Content-Type', 'application/json');
    res.end(JSON.stringify({task: {status: 'idle'}, nasTransfers: false, cloudTransfers: false, nasCleanups: 0}));
  });
  const dataDir = fs.mkdtempSync(path.join(os.tmpdir(), 'taotu-reconnect-quit-race-'));
  let releaseReconnect;
  const reconnectGate = new Promise(resolve => { releaseReconnect = resolve; });

  const mock = runMockMain({
    dataDir,
    stopDelayMs: 10,
    onBackendStart: async (callIndex) => {
      if (callIndex === 1) return {url: srv1.url, pid: 4001, instanceId: '1'.repeat(32)};
      await reconnectGate;
      return {url: srv2.url, pid: 4002, instanceId: '2'.repeat(32)};
    }
  });

  try {
    await waitFor(() => mock.windows[0] && mock.windows[0].webContents.getURL() === srv1.url + '/', 5000, 15, 'srv1 loaded');
    const win = mock.windows[0];
    await srv1.close();

    // Start in-flight reconnect (blocked at backendCommand before server.json is written).
    const reconnectPromise = mock.mainExports.reconnectBackend({force: true});
    await waitFor(() => mock.startCalls.length === 2, 3000, 15, 'reconnect backendCommand started');

    // Trigger quitApplication while reconnect is still in flight.
    const quitPromise = mock.ipcHandlers.get('window-quit')(mock.trustedEvent(srv1.url + '/'));
    await sleep(60);
    assert.equal(mock.stopCalls.length, 0, 'stopBackend must wait until in-flight reconnectBackend settles');

    // Now release the in-flight reconnect.
    releaseReconnect();
    const [reconnectRes, quitRes] = await Promise.all([reconnectPromise, quitPromise]);
    assert.equal(reconnectRes.skipped, true);
    assert.equal(reconnectRes.reason, 'closing');
    assert.deepEqual(quitRes, {ok: true});
    assert.equal(mock.stopCalls.length, 1, 'stopBackend must run once after in-flight reconnect resolves');

    const start2Done = mock.events.indexOf('backend.start.2.done');
    const stopStart = mock.events.indexOf('backend.stop.start');
    assert(start2Done >= 0 && stopStart > start2Done,
      `stopBackend must start strictly after backend.start.2.done, got events: ${JSON.stringify(mock.events)}`);
    assert.deepEqual(win.loadedUrls, [srv1.url + '/'], 'must never call window.loadURL for new backend while quitting');
    assert(srv2Routes.includes('/api/progress'), 'quitApplication must sync origin to newly started backend before probing/stopping');
  } finally {
    await mock.cleanup();
    await srv1.close();
    await srv2.close();
    fs.rmSync(dataDir, {recursive: true, force: true});
  }
});

test('installUpdate waits for in-flight reconnectBackend before stopBackend(true), syncs origin, and never reloads window', async () => {
  const srv1 = await startStubServer();
  const srv2Routes = [];
  const srv2 = await startStubServer((req, res) => {
    srv2Routes.push(req.url);
    res.setHeader('Content-Type', 'application/json');
    if (req.url === '/api/control') {
      res.end(JSON.stringify({ok: true}));
      return;
    }
    res.end(JSON.stringify({task: {status: 'idle'}, queue: {running: false, jobs: []}, nasTransfers: false, cloudTransfers: false, nasCleanups: 0}));
  });
  const dataDir = fs.mkdtempSync(path.join(os.tmpdir(), 'taotu-reconnect-update-race-'));
  let releaseReconnect;
  const reconnectGate = new Promise(resolve => { releaseReconnect = resolve; });
  let spawnedCount = 0;

  class StubUpdater {
    constructor() { this.busy = false; this.state = {status: 'ready'}; }
    check() { return this.state; }
    set(next) { this.state = next; }
    async verifiedInstaller() { return path.join(dataDir, 'fake-setup.exe'); }
  }

  const mock = runMockMain({
    dataDir,
    updaterOverride: StubUpdater,
    stopDelayMs: 10,
    onSpawn: () => {
      spawnedCount++;
      mock.events.push('installer.spawn');
      return {pid: 54321, once(ev, fn) { if (ev === 'spawn') queueMicrotask(fn); }, unref() {}};
    },
    onBackendStart: async (callIndex) => {
      if (callIndex === 1) return {url: srv1.url, pid: 5001, instanceId: '1'.repeat(32)};
      await reconnectGate;
      return {url: srv2.url, pid: 5002, instanceId: '2'.repeat(32)};
    }
  });

  try {
    await waitFor(() => mock.windows[0] && mock.windows[0].webContents.getURL() === srv1.url + '/', 5000, 15, 'srv1 loaded');
    const win = mock.windows[0];
    await srv1.close();

    // Start in-flight reconnect.
    const reconnectPromise = mock.mainExports.reconnectBackend({force: true});
    await waitFor(() => mock.startCalls.length === 2, 3000, 15, 'reconnect backendCommand started');

    // Trigger installUpdate while reconnect is still in flight.
    const installPromise = mock.ipcHandlers.get('update-install')(mock.trustedEvent(srv1.url + '/'));
    await sleep(60);
    assert.equal(mock.stopCalls.length, 0, 'installUpdate must wait until in-flight reconnectBackend settles before stopBackend');
    assert.equal(spawnedCount, 0);

    // Release in-flight reconnect.
    releaseReconnect();
    const [reconnectRes] = await Promise.all([reconnectPromise, installPromise]);
    assert.equal(reconnectRes.skipped, true);
    assert.equal(reconnectRes.reason, 'updating');
    assert.equal(mock.stopCalls.length, 1);
    assert(mock.stopCalls[0].includes('--for-update'), 'installUpdate must pass --for-update to stopBackend');
    assert.equal(spawnedCount, 1);

    const start2Done = mock.events.indexOf('backend.start.2.done');
    const stopStart = mock.events.indexOf('backend.stop.start');
    assert(start2Done >= 0 && stopStart > start2Done,
      `stopBackend(true) must start strictly after backend.start.2.done, got events: ${JSON.stringify(mock.events)}`);
    assert.deepEqual(win.loadedUrls, [srv1.url + '/'], 'must never call window.loadURL for new backend during update');
    assert(srv2Routes.includes('/api/state') && srv2Routes.includes('/api/control'),
      `installUpdate must sync origin to newly started backend before prepare-update, got routes: ${JSON.stringify(srv2Routes)}`);
  } finally {
    await mock.cleanup();
    await srv1.close();
    await srv2.close();
    fs.rmSync(dataDir, {recursive: true, force: true});
  }
});

test('quitApplication still completes stopBackend cleanly if in-flight reconnectBackend fails', async () => {
  const srv1 = await startStubServer();
  const dataDir = fs.mkdtempSync(path.join(os.tmpdir(), 'taotu-reconnect-quit-err-'));
  let rejectReconnect;
  const reconnectGate = new Promise((_resolve, reject) => { rejectReconnect = reject; });

  const mock = runMockMain({
    dataDir,
    stopDelayMs: 10,
    onBackendStart: async (callIndex) => {
      if (callIndex === 1) return {url: srv1.url, pid: 6001, instanceId: '1'.repeat(32)};
      await reconnectGate;
      return {url: srv1.url, pid: 6002, instanceId: '2'.repeat(32)};
    }
  });

  try {
    await waitFor(() => mock.windows[0] && mock.windows[0].webContents.getURL() === srv1.url + '/', 5000, 15, 'srv1 loaded');
    await srv1.close();

    const reconnectPromise = mock.mainExports.reconnectBackend({force: true});
    await waitFor(() => mock.startCalls.length === 2, 3000, 15, 'reconnect backendCommand started');

    const quitPromise = mock.ipcHandlers.get('window-quit')(mock.trustedEvent(srv1.url + '/'));
    await sleep(40);
    assert.equal(mock.stopCalls.length, 0);

    rejectReconnect(new Error('backend start failed'));
    const [reconnectRes, quitRes] = await Promise.all([reconnectPromise, quitPromise]);
    assert.equal(reconnectRes.ok, false);
    assert.deepEqual(quitRes, {ok: true});
    assert.equal(mock.stopCalls.length, 1);
  } finally {
    await mock.cleanup();
    await srv1.close();
    fs.rmSync(dataDir, {recursive: true, force: true});
  }
});

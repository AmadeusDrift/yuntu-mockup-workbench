'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const crypto = require('node:crypto');
const {EventEmitter} = require('node:events');
const fs = require('node:fs');
const http = require('node:http');
const Module = require('node:module');
const net = require('node:net');
const path = require('node:path');
const vm = require('node:vm');
const {spawn, execFileSync} = require('node:child_process');

const DESKTOP_DIR = __dirname;
const WORKBENCH_DIR = path.resolve(DESKTOP_DIR, '..');
const REPO_ROOT = path.resolve(DESKTOP_DIR, '../..');
const MAIN_PATH = path.join(DESKTOP_DIR, 'main.cjs');
const PRELOAD_PATH = path.join(DESKTOP_DIR, 'preload.cjs');
const PACKAGE_PATH = path.join(DESKTOP_DIR, 'package.json');
const PACKAGE_VERSION = JSON.parse(fs.readFileSync(PACKAGE_PATH, 'utf8')).version;
const BUILD_PATH = path.join(DESKTOP_DIR, 'build.py');
const WINDOW_CONTROLS_PATH = path.join(WORKBENCH_DIR, 'web', 'window-controls.js');

const INSTALLED_APP = path.join(process.env.LOCALAPPDATA || '', 'Programs', 'YuntuMockupWorkbench', 'resources', 'app');
const INSTALLED_PYTHON = path.join(INSTALLED_APP, 'python');
const INSTALLED_PYTHON_EXE = path.join(INSTALLED_PYTHON, 'runtime', 'python.exe');
const INSTALLED_MCP_VENDOR = path.join(INSTALLED_APP, 'mcp-vendor');

const MOCK_RENDER_ENGINE = Object.freeze({
  available: true,
  active: 'rust',
  version: PACKAGE_VERSION,
  mode: 'auto',
  performanceMode: 'balanced'
});

const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));

function sha256File(filePath) {
  return crypto.createHash('sha256').update(fs.readFileSync(filePath)).digest('hex');
}

function isPidAlive(pid) {
  if (!Number.isInteger(pid) || pid <= 0) return false;
  try {
    process.kill(pid, 0);
    return true;
  } catch (error) {
    return error && error.code === 'EPERM';
  }
}

async function waitFor(fn, timeoutMs = 30000, intervalMs = 150, label = 'condition') {
  const deadline = Date.now() + timeoutMs;
  for (;;) {
    const value = await fn();
    if (value) return value;
    if (Date.now() >= deadline) throw new Error(`Timed out waiting for ${label}`);
    await sleep(intervalMs);
  }
}

async function freePort() {
  const server = net.createServer();
  await new Promise((resolve, reject) => server.once('error', reject).listen(0, '127.0.0.1', resolve));
  const port = server.address().port;
  await new Promise(resolve => server.close(resolve));
  return port;
}

function makeTempDir(prefix) {
  const base = path.join(REPO_ROOT, '.analysis-temp');
  fs.mkdirSync(base, {recursive: true});
  return fs.mkdtempSync(path.join(base, prefix));
}

function runMockMain({
  backendUrl,
  argvExtra = [],
  envExtra = {},
  dialogResponses = [0],
  stopDelayMs = 10,
  stopError = null,
  startDelayMs = 0,
  startError = null,
  startGate = null,
  trayThrows = false,
  iconMissing = false,
  updaterOverride = null,
  dataDir
}) {
  const events = [];
  const ipcHandlers = new Map();
  const appEmitter = new EventEmitter();
  let userDataPath = dataDir;
  let quitCalls = 0;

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
      quitCalls++;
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
      this.opts = opts;
      this._visible = Boolean(opts.show);
      this._minimized = false;
      this._maximized = false;
      this._destroyed = false;
      this._url = '';
      this.title = opts.title || '';
      this.focused = 0;
      this.moveTopCalls = 0;
      this.sentMessages = [];
      this.webContents = Object.assign(new EventEmitter(), {
        setWindowOpenHandler() {},
        getURL: () => this._url,
        send: (channel, payload) => this.sentMessages.push({channel, payload}),
        session: {setPermissionRequestHandler() {}}
      });
      windows.push(this);
    }
    async loadURL(url) { this._url = url; events.push(`window.loadURL:${url}`); }
    show() { this._visible = true; events.push('window.show'); }
    hide() { this._visible = false; events.push('window.hide'); }
    moveTop() { this.moveTopCalls++; events.push('window.moveTop'); }
    focus() { this.focused++; events.push('window.focus'); }
    minimize() { this._minimized = true; this.emit('minimize'); }
    maximize() { this._maximized = true; this.emit('maximize'); }
    unmaximize() { this._maximized = false; this.emit('unmaximize'); }
    restore() { this._minimized = false; events.push('window.restore'); this.emit('restore'); }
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
    destroy() {
      this._destroyed = true;
      events.push('window.destroy');
    }
  }

  const trays = [];
  class FakeTray extends EventEmitter {
    constructor(image) {
      super();
      if (trayThrows) throw new Error('tray unavailable');
      this.image = image;
      this.toolTip = '';
      this.contextMenu = null;
      this.balloons = [];
      this._destroyed = false;
      trays.push(this);
    }
    setToolTip(tip) { this.toolTip = tip; }
    setContextMenu(menu) { this.contextMenu = menu; }
    displayBalloon(opts) { this.balloons.push(opts); events.push('tray.balloon'); }
    isDestroyed() { return this._destroyed; }
    destroy() { this._destroyed = true; events.push('tray.destroy'); }
  }

  const dialogCalls = [];
  const errorBoxes = [];
  const dialog = {
    async showMessageBox(_parent, opts) {
      dialogCalls.push(opts);
      const response = dialogResponses.length > 1 ? dialogResponses.shift() : dialogResponses[0];
      return {response};
    },
    async showOpenDialog() { return {canceled: true, filePaths: []}; },
    showErrorBox(title, content) { errorBoxes.push({title, content}); }
  };

  const Menu = {
    setApplicationMenu() {},
    buildFromTemplate(template) { return {items: template}; }
  };

  const nativeImage = {
    createFromPath(filePath) {
      if (iconMissing) throw new Error('missing icon');
      return {path: filePath, isEmpty: () => false};
    },
    createEmpty() { return {empty: true, isEmpty: () => true}; }
  };

  const ipcMain = {
    handle(channel, handler) { ipcHandlers.set(channel, handler); }
  };

  const screen = {getPrimaryDisplay: () => ({workAreaSize: {width: 1920, height: 1080}})};
  const shell = {openExternal: async () => {}};
  const fakeElectron = {app, BrowserWindow: FakeBrowserWindow, ipcMain, dialog, Menu, Tray: FakeTray, nativeImage, screen, shell};

  const backendCalls = [];
  const fakeChildProcess = {
    spawn() { throw new Error('unexpected spawn'); },
    execFile(_exe, args, _opts, callback) {
      const cb = typeof _opts === 'function' ? _opts : callback;
      backendCalls.push(args);
      if (args.includes('--stop')) {
        events.push('backend.stop.start');
        setTimeout(() => {
          const err = typeof stopError === 'function' ? stopError() : stopError;
          if (err) {
            events.push('backend.stop.error');
            cb(err);
          } else {
            events.push('backend.stop.done');
            cb(null, {stdout: JSON.stringify({ok: true}), stderr: ''});
          }
        }, stopDelayMs);
      } else if (args.includes('--resolve-data-root')) {
        cb(null, {stdout: JSON.stringify({dataRoot: dataDir}), stderr: ''});
      } else {
        events.push('backend.start.begin');
        const finishStart = () => {
          if (startError) {
            events.push('backend.start.error');
            cb(startError);
          } else {
            events.push('backend.start');
            cb(null, {stdout: JSON.stringify({url: backendUrl, pid: 999999, instanceId: 'a'.repeat(32)}), stderr: ''});
          }
        };
        if (startGate) {
          startGate.then(finishStart);
        } else if (startDelayMs > 0) {
          setTimeout(finishStart, startDelayMs);
        } else {
          finishStart();
        }
      }
    }
  };

  const originalLoad = Module._load;
  const originalArgv = process.argv;
  const originalEnv = {...process.env};
  process.argv = ['electron.exe', MAIN_PATH, `--data-dir=${dataDir}`, ...argvExtra];
  Object.assign(process.env, envExtra);

  delete require.cache[MAIN_PATH];
  Module._load = function patchedLoad(request, parent, isMain) {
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
    for (const key of Object.keys(envExtra)) {
      if (key in originalEnv) process.env[key] = originalEnv[key];
      else delete process.env[key];
    }
    delete require.cache[MAIN_PATH];
  }

  return {
    app,
    windows,
    trays,
    ipcHandlers,
    events,
    dialogCalls,
    errorBoxes,
    backendCalls,
    mainExports,
    get quitCalls() { return quitCalls; },
    trustedEvent() {
      const win = windows[0];
      return {sender: win.webContents, senderFrame: {url: backendUrl + '/'}};
    }
  };
}

test(`1. static syntax checks and package version ${PACKAGE_VERSION}`, () => {
  for (const file of [MAIN_PATH, PRELOAD_PATH, WINDOW_CONTROLS_PATH]) {
    execFileSync(process.execPath, ['--check', file], {stdio: 'pipe'});
  }
  if (fs.existsSync(INSTALLED_PYTHON_EXE)) {
    execFileSync(INSTALLED_PYTHON_EXE, ['-I', '-B', '-m', 'py_compile', BUILD_PATH], {stdio: 'pipe'});
  }
  const pkg = JSON.parse(fs.readFileSync(PACKAGE_PATH, 'utf8'));
  assert.equal(pkg.name, 'yuntu-mockup-workbench');
  assert.match(pkg.version, /^\d+\.\d+\.\d+$/);
  assert.equal(pkg.version, PACKAGE_VERSION);
});

test('2. preload exposes window.desktop.window.quit and window-controls labels close button as 最小化到托盘', async () => {
  const invoked = [];
  let exposed = null;
  const fakeElectron = {
    contextBridge: {exposeInMainWorld(key, value) { exposed = {key, value}; }},
    ipcRenderer: {
      invoke(channel, ...args) { invoked.push({channel, args}); return Promise.resolve({channel, args}); },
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
  assert.equal(exposed.value.isDesktop, true);
  assert.equal(Object.isFrozen(exposed.value), true);
  assert.equal(Object.isFrozen(exposed.value.window), true);
  assert.equal(typeof exposed.value.window.quit, 'function');
  await exposed.value.window.quit();
  await exposed.value.window.action('close');
  assert.deepEqual(invoked, [
    {channel: 'window-quit', args: []},
    {channel: 'window-action', args: ['close']}
  ]);

  const createdButtons = [];
  class FakeElement {
    constructor(tag) {
      this.tag = tag;
      this.className = '';
      this.dataset = {};
      this.attrs = {};
      this.children = [];
      this.listeners = {};
      this.title = '';
      this.textContent = '';
    }
    setAttribute(name, value) { this.attrs[name] = value; }
    getAttribute(name) { return this.attrs[name]; }
    append(...nodes) { this.children.push(...nodes); }
    addEventListener(name, fn) { this.listeners[name] = fn; }
    querySelector(selector) {
      if (selector === '.window-controls') return this.children.find(c => c.className === 'window-controls') || null;
      return null;
    }
    get firstElementChild() { return this.children[0] || {append() {}}; }
  }
  const topbar = new FakeElement('header');
  topbar.children.push(new FakeElement('div'));
  const controlsSource = fs.readFileSync(WINDOW_CONTROLS_PATH, 'utf8');
  const doc = {
    documentElement: {classList: {add() {}}},
    createElement(tag) {
      const el = new FakeElement(tag);
      if (tag === 'button') createdButtons.push(el);
      return el;
    },
    querySelector(selector) {
      if (selector === '.topbar') return topbar;
      if (selector === '[data-window-action="maximize"]') return createdButtons.find(b => b.dataset.windowAction === 'maximize') || null;
      if (selector === '.window-version') return null;
      if (selector === '#app') return {};
      return null;
    }
  };
  const ctx = {
    window: {desktop: {window: {state: async () => ({maximized: false, version: PACKAGE_VERSION}), action: async () => {}, onState: () => () => {}}}},
    document: doc,
    MutationObserver: class { observe() {} },
    console
  };
  vm.createContext(ctx);
  vm.runInContext(controlsSource, ctx);
  const closeButton = createdButtons.find(b => b.dataset.windowAction === 'close');
  assert(closeButton, 'close button should be mounted');
  assert.equal(closeButton.title, '最小化到托盘');
  assert.equal(closeButton.getAttribute('aria-label'), '最小化到托盘');
});

test('3. tray lifecycle: close hides to tray, balloon once, click restores+moveTop, dynamic status & disconnect fallback, active-task quit confirm & zero-skip stopBackend', async () => {
  let progressPayload = {task: {status: 'idle'}, nasTransfers: false, cloudTransfers: false, nasCleanups: 0, renderEngine: MOCK_RENDER_ENGINE};
  let failProgress = false;
  let progressResponses = 0;
  const server = http.createServer((req, res) => {
    if (failProgress && req.url === '/api/progress') {
      res.statusCode = 500;
      res.setHeader('Content-Type', 'application/json');
      res.end(JSON.stringify({error: 'backend unavailable'}), () => { progressResponses += 1; });
      return;
    }
    res.setHeader('Content-Type', 'application/json');
    if (req.url === '/api/progress' || req.url === '/api/state') {
      res.end(JSON.stringify(progressPayload), () => {
        if (req.url === '/api/progress') progressResponses += 1;
      });
    } else {
      res.end(JSON.stringify({ok: true}));
    }
  });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  const backendUrl = `http://127.0.0.1:${server.address().port}`;
  const dataDir = makeTempDir('tray-sim-');

  try {
    const mock = runMockMain({backendUrl, dataDir, dialogResponses: [1, 0], stopDelayMs: 30, iconMissing: true});
    await waitFor(() => mock.windows[0] && mock.windows[0].webContents.getURL() === backendUrl + '/', 5000, 20, 'window loaded');

    const win = mock.windows[0];
    const tray = mock.trays[0];
    assert(tray, 'tray should be created after backend starts even when app.ico is unavailable');
    assert.equal(tray.image.empty, true, 'fallback empty icon should prevent crash');
    assert.equal(win.isVisible(), true);

    const menuItems = tray.contextMenu.items;
    assert.equal(menuItems.length, 4);
    assert.equal(menuItems[0].label, '显示套图工作台');
    assert.equal(menuItems[1].label, '状态：空闲');
    assert.equal(menuItems[1].enabled, false);
    assert.equal(menuItems[2].type, 'separator');
    assert.equal(menuItems[3].label, '保存进度并彻底退出');

    // Close defaults to hiding to tray (does not stop backend or quit).
    await sleep(30);
    const beforeFirstClose = progressResponses;
    await mock.ipcHandlers.get('window-action')(mock.trustedEvent(), 'close');
    assert.equal(win.isVisible(), false, 'closing window hides it instead of destroying');
    assert.equal(win.isDestroyed(), false);
    assert.equal(tray.isDestroyed(), false);
    assert.equal(tray.balloons.length, 1, 'first hide triggers balloon');
    assert.match(tray.balloons[0].title, /托盘/);
    assert.equal(mock.quitCalls, 0);
    assert.equal(mock.backendCalls.filter(args => args.includes('--stop')).length, 0);
    await waitFor(() => progressResponses > beforeFirstClose, 3000, 10, 'first close poll settled');
    await sleep(20);

    // Click tray icon restores, moves to top, and focuses window; second close hides without duplicate balloon.
    win.minimize();
    const eventsBeforeClick = mock.events.length;
    tray.emit('click');
    assert.equal(win.isMinimized(), false);
    assert.equal(win.isVisible(), true);
    assert(win.moveTopCalls >= 1, 'showMainWindow should call moveTop before focus');
    const clickSlice = mock.events.slice(eventsBeforeClick);
    assert(clickSlice.indexOf('window.moveTop') >= 0 && clickSlice.indexOf('window.moveTop') < clickSlice.indexOf('window.focus'));

    const prevResponses = progressResponses;
    win.close();
    assert.equal(win.isVisible(), false);
    assert.equal(tray.balloons.length, 1, 'subsequent hide does not spam balloons');
    await waitFor(() => progressResponses > prevResponses, 3000, 10, 'second close poll settled');
    await sleep(20);

    // Dynamic status updates from /api/progress.
    progressPayload = {task: {status: 'running'}, nasTransfers: false, cloudTransfers: false, nasCleanups: 0, renderEngine: MOCK_RENDER_ENGINE};
    win.close();
    await waitFor(() => tray.contextMenu.items[1].label === '状态：套图中…', 5000, 20, 'tray running status');
    assert.equal(tray.contextMenu.items[1].enabled, false);
    await sleep(20);

    progressPayload = {task: {status: 'idle'}, nasTransfers: false, cloudTransfers: true, nasCleanups: 0, renderEngine: MOCK_RENDER_ENGINE};
    win.close();
    await waitFor(() => tray.contextMenu.items[1].label === '状态：上传中…', 5000, 20, 'tray uploading status');
    await sleep(20);

    // Two consecutive progress failures switch status to disconnected; recovery clears failure streak.
    failProgress = true;
    const beforeFail1 = progressResponses;
    win.close();
    await waitFor(() => progressResponses > beforeFail1, 3000, 10, 'first failure poll settled');
    await sleep(20);
    assert.equal(tray.contextMenu.items[1].label, '状态：上传中…', 'single failure should not flicker disconnected');
    win.close();
    await waitFor(() => tray.contextMenu.items[1].label === '状态：后台未连接', 5000, 20, 'tray disconnected after 2 failures');
    await sleep(20);
    failProgress = false;
    win.close();
    await waitFor(() => tray.contextMenu.items[1].label === '状态：上传中…', 5000, 20, 'tray recovers after reconnect');

    // Active task quit -> canceled keeps app & backend running.
    const canceledResult = await mock.ipcHandlers.get('window-quit')(mock.trustedEvent());
    assert.deepEqual(canceledResult, {ok: false, canceled: true});
    assert.equal(mock.dialogCalls.length, 1);
    assert.equal(mock.quitCalls, 0);
    assert.equal(tray.isDestroyed(), false);
    assert.equal(mock.backendCalls.filter(args => args.includes('--stop')).length, 0);

    // Active task quit -> confirmed executes stopBackend BEFORE destroying tray & window & app.quit; concurrent calls blocked.
    const quitPromise = mock.ipcHandlers.get('window-quit')(mock.trustedEvent());
    const reentrantResult = await mock.ipcHandlers.get('window-quit')(mock.trustedEvent());
    assert.deepEqual(reentrantResult, {ok: false, busy: true});
    const quitResult = await quitPromise;
    assert.deepEqual(quitResult, {ok: true});
    assert.equal(mock.dialogCalls.length, 2);
    assert.equal(mock.backendCalls.filter(args => args.includes('--stop')).length, 1);
    assert.equal(tray.isDestroyed(), true);
    assert.equal(win.isDestroyed(), true);

    const stopStart = mock.events.indexOf('backend.stop.start');
    const stopDone = mock.events.indexOf('backend.stop.done');
    const trayDestroy = mock.events.indexOf('tray.destroy');
    const winDestroy = mock.events.indexOf('window.destroy');
    const appQuit = mock.events.indexOf('app.quit');
    assert(stopStart >= 0 && stopStart < stopDone && stopDone < trayDestroy && trayDestroy < winDestroy && winDestroy < appQuit,
      `unexpected shutdown order: ${JSON.stringify(mock.events)}`);
  } finally {
    server.close();
    fs.rmSync(dataDir, {recursive: true, force: true});
  }
});

test('4. before-quit does not skip stopBackend and --quit-on-close compatibility works', async () => {
  const server = http.createServer((_req, res) => {
    res.setHeader('Content-Type', 'application/json');
    res.end(JSON.stringify({task: {status: 'idle'}, nasTransfers: false, cloudTransfers: false, nasCleanups: 0, renderEngine: MOCK_RENDER_ENGINE}));
  });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  const backendUrl = `http://127.0.0.1:${server.address().port}`;
  const dataDirA = makeTempDir('tray-before-quit-');
  const dataDirB = makeTempDir('tray-quit-on-close-');

  try {
    const a = runMockMain({backendUrl, dataDir: dataDirA, stopDelayMs: 20});
    await waitFor(() => a.windows[0] && a.windows[0].webContents.getURL() === backendUrl + '/', 5000, 20, 'a loaded');
    a.app.quit();
    await waitFor(() => a.events.includes('backend.stop.done') && a.trays[0].isDestroyed(), 5000, 20, 'before-quit stopped backend');
    assert.equal(a.backendCalls.filter(args => args.includes('--stop')).length, 1);

    const b = runMockMain({backendUrl, dataDir: dataDirB, argvExtra: ['--quit-on-close'], stopDelayMs: 20});
    await waitFor(() => b.windows[0] && b.windows[0].webContents.getURL() === backendUrl + '/', 5000, 20, 'b loaded');
    b.windows[0].close();
    await waitFor(() => b.events.includes('backend.stop.done') && b.trays[0].isDestroyed() && b.windows[0].isDestroyed(), 5000, 20, 'quit-on-close finished');
    assert.equal(b.backendCalls.filter(args => args.includes('--stop')).length, 1);
  } finally {
    server.close();
    fs.rmSync(dataDirA, {recursive: true, force: true});
    fs.rmSync(dataDirB, {recursive: true, force: true});
  }
});

test('5. installUpdate offers 60s wait extension after 45s with /api/progress budget, wakes hidden window, and defers cleanly without error', async () => {
  const source = fs.readFileSync(MAIN_PATH, 'utf8').split('async function installUpdate() {')[1].split('\nfunction api(')[0];
  let fakeNow = 1_700_000_000_000;
  let progressPolls = 0;
  const budgets = [];
  const dialogs = [];
  let shownCalls = 0;
  let stopped = 0;
  let spawned = 0;
  let clearUpdateCalls = 0;
  let reconnectCalls = 0;

  const updater = {
    busy: false,
    state: {status: 'ready'},
    verifiedInstaller: async () => '/fake/installer.exe',
    set(next) { this.state = next; }
  };

  const dialogQueue = [0, 0, 1]; // confirm update -> wait 60s -> defer (暂不更新)
  const context = {
    updater,
    installInFlight: false,
    closing: false,
    exiting: false,
    app: {getPath: () => '/program/app.exe', quit() {}},
    dataRoot: '/profile',
    path,
    window: {destroy() {}, isDestroyed: () => false},
    showMainWindow: () => { shownCalls++; },
    reconnectBackend: async () => { reconnectCalls++; return {ok: true}; },
    dialog: {
      showMessageBox: async (_parent, opts) => {
        dialogs.push(opts);
        return {response: dialogQueue.length ? dialogQueue.shift() : 1};
      },
      showErrorBox() {}
    },
    backendCommand: async args => { if (args.includes('--clear-update')) clearUpdateCalls++; return {ok: true}; },
    api: async (route, _body, timeoutMs) => {
      if (route === '/api/control') return {ok: true};
      if (route === '/api/progress') {
        progressPolls++;
        budgets.push(timeoutMs);
        return {task: {status: 'stopping'}, nasTransfers: false, cloudTransfers: false, nasCleanups: 0};
      }
      return {task: {status: 'running'}, nasTransfers: false, cloudTransfers: false, nasCleanups: 0};
    },
    stopBackend: async () => { stopped++; },
    spawn: () => { spawned++; return {once() {}, unref() {}}; },
    Date: {now: () => fakeNow},
    setTimeout: (fn, ms) => { fakeNow += ms; queueMicrotask(fn); }
  };

  vm.createContext(context);
  vm.runInContext('async function installUpdate() {' + source, context);

  await context.installUpdate();
  assert.equal(shownCalls, 3, 'hidden window must be woken for initial confirmation and each wait-extension dialog');
  assert.equal(dialogs.length, 3);
  assert.deepEqual([...dialogs[1].buttons], ['继续等待 60 秒', '暂不更新']);
  assert.deepEqual([...dialogs[2].buttons], ['继续等待 60 秒', '暂不更新']);
  assert.equal(context.installInFlight, false, 'installInFlight must roll back after deferring');
  assert.equal(context.closing, false, 'closing must remain false after deferring');
  assert.equal(stopped, 0, 'stopBackend must not be called after deferring');
  assert.equal(spawned, 0, 'installer must not be spawned after deferring');
  assert.equal(clearUpdateCalls, 0, 'deferring before stoppingForUpdate must not run --clear-update');
  assert.equal(updater.state.status, 'ready', 'choosing 暂不更新 must restore ready status instead of error');
  assert.equal(reconnectCalls, 1, 'deferring must trigger fallback reconnect check');
  assert(progressPolls >= 420, `expected /api/progress polling over 45s + 60s (~420 polls), got ${progressPolls}`);
  assert(budgets.every(b => typeof b === 'number' && b >= 500 && b <= 3000), `unexpected timeout budgets: ${JSON.stringify(budgets.slice(0, 5))}`);
});

test('6. P0/P1 regressions: startup orphan cleanup, quit-during-startup, no-tray fallback, 404-only fallback & stopBackend error recovery', async () => {
  // 6a. Startup backend failure/timeout still triggers stopBackend because backendStartAttempted=true.
  const dirA = makeTempDir('tray-start-fail-');
  try {
    const a = runMockMain({
      backendUrl: 'http://127.0.0.1:1',
      dataDir: dirA,
      startError: new Error('startup timed out'),
      stopDelayMs: 10
    });
    await waitFor(() => a.events.includes('backend.stop.done') && a.errorBoxes.length === 1, 5000, 20, 'startup failure cleanup');
    assert.equal(a.backendCalls.filter(args => args.includes('--stop')).length, 1, 'must stop potential orphan backend after start attempt fails');
    assert.equal(a.trays.length, 0, 'tray must not be created before backend starts');
    assert.equal(a.errorBoxes[0].title, '套图工作台未能打开');
  } finally {
    fs.rmSync(dirA, {recursive: true, force: true});
  }

  // 6b. Quit during startup window stops backend after backendCommand resolves and skips writing desktop-status.json / loadURL.
  const dirB = makeTempDir('tray-start-quit-');
  try {
    let releaseStart;
    const gate = new Promise(resolve => { releaseStart = resolve; });
    const b = runMockMain({
      backendUrl: 'http://127.0.0.1:1',
      dataDir: dirB,
      startGate: gate,
      stopDelayMs: 10
    });
    await waitFor(() => b.events.includes('backend.start.begin'), 5000, 20, 'backend start began');
    assert.equal(b.trays.length, 0, 'tray delayed until backend is ready');
    b.app.quit();
    await waitFor(() => b.events.includes('backend.stop.done'), 5000, 20, 'first stop during startup quit');
    releaseStart();
    await waitFor(() => b.backendCalls.filter(args => args.includes('--stop')).length >= 2, 5000, 20, 'post-resolve orphan stop');
    assert.equal(fs.existsSync(path.join(dirB, 'desktop-status.json')), false, 'must not write desktop-status.json after quit');
    assert.equal(b.events.some(e => e.startsWith('window.loadURL:')), false, 'must not loadURL after quit');
    assert.equal(b.errorBoxes.length, 0, 'must not show startup error box when exiting=true');
  } finally {
    fs.rmSync(dirB, {recursive: true, force: true});
  }

  // 6c. No-tray fallback prevents black-hole hidden window: closing falls back to quitApplication.
  const idleServer = http.createServer((_req, res) => {
    res.setHeader('Content-Type', 'application/json');
    res.end(JSON.stringify({task: {status: 'idle'}, nasTransfers: false, cloudTransfers: false, nasCleanups: 0, renderEngine: MOCK_RENDER_ENGINE}));
  });
  await new Promise(resolve => idleServer.listen(0, '127.0.0.1', resolve));
  const idleUrl = `http://127.0.0.1:${idleServer.address().port}`;
  const dirC = makeTempDir('tray-no-tray-');
  try {
    const c = runMockMain({backendUrl: idleUrl, dataDir: dirC, trayThrows: true, stopDelayMs: 15});
    await waitFor(() => c.windows[0] && c.windows[0].webContents.getURL() === idleUrl + '/', 5000, 20, 'c loaded');
    assert.equal(c.trays.length, 0);
    c.windows[0].close();
    await waitFor(() => c.events.includes('backend.stop.done') && c.windows[0].isDestroyed(), 5000, 20, 'no-tray close quits app');
    assert.equal(c.events.includes('window.hide'), false, 'must not hide window when tray is unavailable');
    assert.equal(c.backendCalls.filter(args => args.includes('--stop')).length, 1);
  } finally {
    idleServer.close();
    fs.rmSync(dirC, {recursive: true, force: true});
  }

  // 6d. quitApplication 404 fallback vs non-404 direct stop, and stopBackend error restores window title & tray status.
  const seenRoutes = [];
  let mode = '404';
  const probeServer = http.createServer((req, res) => {
    seenRoutes.push(req.url);
    res.setHeader('Content-Type', 'application/json');
    if (req.url === '/api/progress' && mode === '404') {
      res.statusCode = 404;
      res.end(JSON.stringify({error: 'not found'}));
      return;
    }
    if (req.url === '/api/progress' && mode === '500') {
      res.statusCode = 500;
      res.end(JSON.stringify({error: 'internal error'}));
      return;
    }
    res.end(JSON.stringify({task: {status: 'idle'}, nasTransfers: false, cloudTransfers: false, nasCleanups: 0, renderEngine: MOCK_RENDER_ENGINE}));
  });
  await new Promise(resolve => probeServer.listen(0, '127.0.0.1', resolve));
  const probeUrl = `http://127.0.0.1:${probeServer.address().port}`;
  const dirD = makeTempDir('tray-quit-recovery-');
  try {
    let failStop = true;
    const d = runMockMain({
      backendUrl: probeUrl,
      dataDir: dirD,
      stopDelayMs: 10,
      stopError: () => (failStop ? new Error('still saving') : null)
    });
    await waitFor(() => d.windows[0] && d.windows[0].webContents.getURL() === probeUrl + '/', 5000, 20, 'd loaded');

    // First quit attempt: /api/progress returns 500 (non-404 -> must NOT fall back to /api/state) and stopBackend fails.
    seenRoutes.length = 0;
    mode = '500';
    await assert.rejects(() => d.ipcHandlers.get('window-quit')(d.trustedEvent()), /still saving/);
    assert.equal(seenRoutes.includes('/api/state'), false, 'non-404 /api/progress error must not fall back to /api/state');
    assert.equal(d.windows[0].title, `套图工作台 v${PACKAGE_VERSION}`, 'window title must be restored after stopBackend error');
    assert.notEqual(d.trays[0].contextMenu.items[1].label, '状态：正在保存进度并退出…', 'tray label must not stay stuck on exiting');

    // Second quit attempt: /api/progress returns 404 -> falls back to /api/state -> succeeds cleanly.
    seenRoutes.length = 0;
    mode = '404';
    failStop = false;
    const res = await d.ipcHandlers.get('window-quit')(d.trustedEvent());
    assert.deepEqual(res, {ok: true});
    assert.equal(seenRoutes.includes('/api/state'), true, '404 /api/progress should fall back to /api/state');
  } finally {
    probeServer.close();
    fs.rmSync(dirD, {recursive: true, force: true});
  }

  // 6e. P0-2: installInFlight blocks quitApplication() and before-quit; failure before stoppingForUpdate never clears update marker or quits.
  const mutexServer = http.createServer((_req, res) => {
    res.setHeader('Content-Type', 'application/json');
    res.end(JSON.stringify({task: {status: 'idle'}, nasTransfers: false, cloudTransfers: false, nasCleanups: 0, renderEngine: MOCK_RENDER_ENGINE}));
  });
  await new Promise(resolve => mutexServer.listen(0, '127.0.0.1', resolve));
  const mutexUrl = `http://127.0.0.1:${mutexServer.address().port}`;
  const dirE = makeTempDir('tray-install-mutex-');
  try {
    let rejectVerify;
    const verifyGate = new Promise((_resolve, reject) => { rejectVerify = reject; });
    class StubUpdater {
      constructor() { this.busy = false; this.state = {status: 'ready'}; }
      check() { return this.state; }
      set(next) { this.state = next; }
      verifiedInstaller() { return verifyGate; }
    }
    const e = runMockMain({backendUrl: mutexUrl, dataDir: dirE, updaterOverride: StubUpdater, stopDelayMs: 10});
    await waitFor(() => e.windows[0] && e.windows[0].webContents.getURL() === mutexUrl + '/', 5000, 20, 'e loaded');

    const installPromise = e.ipcHandlers.get('update-install')(e.trustedEvent());
    const blockedQuit = await e.ipcHandlers.get('window-quit')(e.trustedEvent());
    assert.deepEqual(blockedQuit, {ok: false, busy: true}, 'quitApplication must return busy while installInFlight');

    e.app.quit();
    await sleep(40);
    assert.equal(e.backendCalls.filter(args => args.includes('--stop')).length, 0, 'before-quit must not stop backend while installInFlight');

    rejectVerify(new Error('installer corrupt'));
    await installPromise;
    assert.equal(e.backendCalls.filter(args => args.includes('--clear-update')).length, 0, 'failure before stoppingForUpdate must not run --clear-update');
    assert.equal(e.errorBoxes.length, 0, 'failure before stoppingForUpdate must not show fatal error box');

    // Once installInFlight rolls back, quitApplication works normally.
    const finalQuit = await e.ipcHandlers.get('window-quit')(e.trustedEvent());
    assert.deepEqual(finalQuit, {ok: true});
    assert.equal(e.backendCalls.filter(args => args.includes('--stop')).length, 1);
  } finally {
    mutexServer.close();
    fs.rmSync(dirE, {recursive: true, force: true});
  }
});

test('7. build.py excludes native-src/target/debug artifacts, guards Windows locks & --electron-from, and passes live Electron E2E', {timeout: 240000}, async () => {
  assert(fs.existsSync(INSTALLED_PYTHON_EXE), `Portable python required at ${INSTALLED_PYTHON_EXE}`);
  assert(fs.existsSync(INSTALLED_MCP_VENDOR), `MCP vendor required at ${INSTALLED_MCP_VENDOR}`);

  const env = {...process.env, MOCKUP_RUNTIME_ROOT: INSTALLED_PYTHON, PYTHONIOENCODING: 'utf-8'};

  // 7a. Invalid --python-from should fail cleanly.
  const badPyDir = makeTempDir('bad-python-');
  try {
    assert.throws(() => {
      execFileSync(INSTALLED_PYTHON_EXE, ['-I', '-B', BUILD_PATH, '--portable-only', '--candidate', '--python-from', badPyDir, '--mcp-vendor', INSTALLED_MCP_VENDOR], {
        cwd: REPO_ROOT, env, encoding: 'utf8', stdio: 'pipe'
      });
    }, error => /runtime\/python\.exe/.test((error.stderr || '') + (error.stdout || '')));
  } finally {
    fs.rmSync(badPyDir, {recursive: true, force: true});
  }

  // 7b. Unit check: build.py source exclusions, readonly cleanup, lock detection, and --electron-from guard.
  const unitResult = execFileSync(INSTALLED_PYTHON_EXE, ['-B', '-c', [
    'import importlib.util, json, os, pathlib, shutil, stat, tempfile',
    'from unittest.mock import patch',
    `spec = importlib.util.spec_from_file_location("desktop_build_mod", r"${BUILD_PATH}")`,
    'mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)',
    `assert mod.VERSION == ${JSON.stringify(PACKAGE_VERSION)}`,
    'assert mod.is_tracked_source(pathlib.Path("native/htc_native_core.dll")) is True',
    'assert mod.is_tracked_source(pathlib.Path("native/manifest.json")) is True',
    'assert mod.is_tracked_source(pathlib.Path("native/htc_native_core.pdb")) is False',
    'assert mod.is_tracked_source(pathlib.Path("native/htc_native_core.lib")) is False',
    'assert mod.is_tracked_source(pathlib.Path("native/htc_native_core.exp")) is False',
    'assert mod.is_tracked_source(pathlib.Path("native/htc_native_core.def")) is False',
    'assert mod.is_tracked_source(pathlib.Path("native/temp.tmp")) is False',
    'assert mod.is_tracked_source(pathlib.Path("native-src/src/lib.rs")) is False',
    'assert mod.is_tracked_source(pathlib.Path("native-src/target/release/core.dll")) is False',
    'assert mod.is_tracked_source(pathlib.Path("target/debug/a.dll")) is False',
    'assert mod.is_tracked_source(pathlib.Path(".git/hooks/a.py")) is False',
    'assert mod.is_tracked_source(pathlib.Path("data/templates.json")) is False',
    'for pat in ("*.pdb", "*.lib", "*.exp", "*.def", "*.tmp"): assert pat in mod.NATIVE_IGNORE_PATTERNS',
    // Verify clean_stage_directory handles readonly files and refuses destructive delete when locked.
    'test_rel = mod.project / "release" / "candidates" / "_unit_clean_check"',
    `test_stage = test_rel / ${JSON.stringify(`套图工作台-v${PACKAGE_VERSION}`)}`,
    'try:',
    '  test_stage.mkdir(parents=True, exist_ok=True)',
    '  ro = test_stage / "readonly.txt"; ro.write_text("x", encoding="utf-8"); os.chmod(ro, stat.S_IREAD)',
    '  with patch.object(mod.os, "rename", side_effect=PermissionError("locked")):',
    '    try:',
    '      mod.clean_stage_directory(test_stage, test_rel)',
    '      raise AssertionError("expected PermissionError")',
    '    except PermissionError as exc:',
    '      assert "关闭正在运行的候选版" in str(exc)',
    '      assert ro.exists(), "original stage must remain intact when locked"',
    '  mod.clean_stage_directory(test_stage, test_rel)',
    '  assert not test_stage.exists()',
    'finally:',
    '  if test_rel.exists(): mod.rmtree_readonly(test_rel)',
    'print(json.dumps({"ok": True}))'
  ].join('\n')], {cwd: REPO_ROOT, env, encoding: 'utf8', stdio: 'pipe'});
  assert.equal(JSON.parse(unitResult.trim()).ok, true);

  // 7c. Real candidate portable build -> preserve any pre-existing user candidate -> verify manifest & live Electron E2E.
  const candidateRoot = path.join(REPO_ROOT, 'release', 'candidates', PACKAGE_VERSION);
  const stageDir = path.join(candidateRoot, `套图工作台-v${PACKAGE_VERSION}`);
  const exePath = path.join(stageDir, '套图工作台.exe');
  const isolatedProfile = makeTempDir('electron-live-profile-');
  let backupCandidate = null;
  if (fs.existsSync(candidateRoot)) {
    backupCandidate = path.join(makeTempDir('candidate-backup-'), PACKAGE_VERSION);
    fs.renameSync(candidateRoot, backupCandidate);
  }
  let child = null;
  let backendPid = null;
  let socket = null;

  try {
    fs.mkdirSync(path.join(stageDir, 'resources', 'app', 'workbench'), {recursive: true});
    const staleFile = path.join(stageDir, 'resources', 'app', 'workbench', 'stale_leftover.py');
    fs.writeFileSync(staleFile, '# stale\n');

    execFileSync(INSTALLED_PYTHON_EXE, [
      '-B', BUILD_PATH,
      '--portable-only', '--candidate',
      '--python-from', INSTALLED_PYTHON,
      '--mcp-vendor', INSTALLED_MCP_VENDOR
    ], {cwd: REPO_ROOT, env, encoding: 'utf8', stdio: 'pipe', timeout: 180000});

    assert.equal(fs.existsSync(staleFile), false, 'stale file from previous candidate build must be cleaned');
    assert.equal(fs.existsSync(exePath), true, 'portable exe must be created');

    // Verify passing an external --electron-from when stage cannot be cleanly replaced raises ValueError (no silent ignore).
    const fakeExternalElectron = makeTempDir('fake-electron-');
    try {
      const fakeBuild = path.join(fakeExternalElectron, `套图工作台-v${PACKAGE_VERSION}`);
      fs.mkdirSync(path.join(fakeBuild, 'resources', 'app'), {recursive: true});
      fs.writeFileSync(path.join(fakeBuild, '套图工作台.exe'), 'MZ');
      fs.writeFileSync(path.join(fakeBuild, 'resources', 'app', 'package.json'), JSON.stringify({name: 'yuntu-mockup-workbench', version: PACKAGE_VERSION}));
      fs.writeFileSync(path.join(fakeExternalElectron, 'desktop-build.json'), JSON.stringify({version: PACKAGE_VERSION, electron: '45.1.0'}));
      assert.throws(() => {
        execFileSync(INSTALLED_PYTHON_EXE, [
          '-B', BUILD_PATH, '--portable-only', '--candidate',
          '--python-from', INSTALLED_PYTHON,
          '--electron-from', fakeBuild
        ], {cwd: REPO_ROOT, env, encoding: 'utf8', stdio: 'pipe'});
      }, error => /无法应用外部 --electron-from/.test((error.stderr || '') + (error.stdout || '')));
    } finally {
      fs.rmSync(fakeExternalElectron, {recursive: true, force: true});
    }

    const manifestPath = path.join(stageDir, 'resources', 'app', 'install-manifest.json');
    const buildMetaPath = path.join(candidateRoot, 'desktop-build.json');
    const manifest = JSON.parse(fs.readFileSync(manifestPath, 'utf8'));
    const buildMeta = JSON.parse(fs.readFileSync(buildMetaPath, 'utf8'));
    assert.equal(manifest.version, PACKAGE_VERSION);
    assert.equal(buildMeta.version, PACKAGE_VERSION);

    const byPath = new Map(manifest.files.map(entry => [entry.path, entry]));
    for (const requiredRel of [
      '套图工作台.exe',
      'resources/app/main.cjs',
      'resources/app/preload.cjs',
      'resources/app/package.json',
      'resources/app/app.ico',
      'resources/app/workbench/web/window-controls.js',
      'resources/app/python/runtime/python.exe'
    ]) {
      const entry = byPath.get(requiredRel);
      assert(entry, `install-manifest.json missing ${requiredRel}`);
      const diskPath = path.join(stageDir, ...requiredRel.split('/'));
      assert.equal(sha256File(diskPath), entry.sha256, `SHA-256 mismatch for ${requiredRel}`);
    }

    // Launch real built Electron app with an isolated profile and inspect over CDP.
    const debugPort = await freePort();
    child = spawn(exePath, [
      `--data-dir=${isolatedProfile}`,
      '--start-hidden',
      `--remote-debugging-port=${debugPort}`
    ], {windowsHide: true, stdio: 'ignore'});
    const childExited = new Promise(resolve => child.once('exit', (code, signal) => resolve({code, signal})));

    const statusFile = path.join(isolatedProfile, 'desktop-status.json');
    const desktopStatus = await waitFor(() => {
      if (!fs.existsSync(statusFile)) return null;
      try { return JSON.parse(fs.readFileSync(statusFile, 'utf8')); } catch { return null; }
    }, 45000, 200, 'desktop-status.json');

    backendPid = desktopStatus.backend_pid;
    assert.equal(isPidAlive(desktopStatus.desktop_pid), true, 'desktop process should be alive');
    assert.equal(isPidAlive(backendPid), true, 'backend process should be alive');

    const progressRes = await fetch(desktopStatus.url + '/api/progress');
    assert.equal(progressRes.status, 200);
    const progressData = await progressRes.json();
    assert('task' in progressData && 'nasTransfers' in progressData && 'cloudTransfers' in progressData && 'nasCleanups' in progressData);

    const target = await waitFor(async () => {
      try {
        const list = await (await fetch(`http://127.0.0.1:${debugPort}/json/list`)).json();
        return list.find(item => item.type === 'page' && item.url === desktopStatus.url + '/');
      } catch { return null; }
    }, 30000, 200, 'CDP page target');

    socket = new WebSocket(target.webSocketDebuggerUrl);
    await new Promise((resolve, reject) => {
      socket.addEventListener('open', resolve, {once: true});
      socket.addEventListener('error', reject, {once: true});
    });
    let seq = 0;
    const pending = new Map();
    socket.addEventListener('message', event => {
      const msg = JSON.parse(event.data);
      if (!msg.id) return;
      const entry = pending.get(msg.id);
      if (!entry) return;
      clearTimeout(entry.timer);
      pending.delete(msg.id);
      if (msg.error) entry.reject(new Error(msg.error.message));
      else entry.resolve(msg.result);
    });
    const cdp = (method, params = {}) => new Promise((resolve, reject) => {
      const id = ++seq;
      const timer = setTimeout(() => { pending.delete(id); reject(new Error(method + ' timed out')); }, 20000);
      pending.set(id, {resolve, reject, timer});
      socket.send(JSON.stringify({id, method, params}));
    });
    const evalPage = async expression => {
      const result = await cdp('Runtime.evaluate', {expression, awaitPromise: true, returnByValue: true});
      if (result.exceptionDetails) throw new Error(result.exceptionDetails.exception?.description || result.exceptionDetails.text);
      return result.result?.value;
    };

    const uiCheck = await waitFor(() => evalPage(`(() => {
      const btn = document.querySelector('[data-window-action="close"]');
      if (!btn) return null;
      return {
        isDesktop: Boolean(window.desktop && window.desktop.isDesktop),
        hasQuit: typeof window.desktop?.window?.quit === 'function',
        closeTitle: btn.title,
        closeAria: btn.getAttribute('aria-label')
      };
    })()`), 15000, 150, 'window controls mounted');
    assert.deepEqual(uiCheck, {
      isDesktop: true,
      hasQuit: true,
      closeTitle: '最小化到托盘',
      closeAria: '最小化到托盘'
    });

    // Clicking close must minimize to tray (both desktop & backend stay alive).
    await evalPage(`window.desktop.window.action('close')`);
    await sleep(1500);
    assert.equal(child.exitCode, null, 'desktop process must remain alive after close (minimized to tray)');
    assert.equal(isPidAlive(backendPid), true, 'backend must remain alive after minimize to tray');
    const healthAfterClose = await fetch(desktopStatus.url + '/api/health');
    assert.equal(healthAfterClose.status, 200);

    // Calling window.desktop.window.quit() must cleanly stop backend and exit with zero orphan processes.
    socket.send(JSON.stringify({id: ++seq, method: 'Runtime.evaluate', params: {expression: 'window.desktop.window.quit()'}}));
    const exitInfo = await Promise.race([
      childExited,
      sleep(30000).then(() => { throw new Error('Electron app did not exit within 30s after window.quit()'); })
    ]);
    assert.equal(exitInfo.code, 0, `expected clean exit code 0, got ${JSON.stringify(exitInfo)}`);
    await waitFor(() => !isPidAlive(backendPid), 10000, 150, 'backend process exited cleanly');
    assert.equal(isPidAlive(desktopStatus.desktop_pid), false, 'desktop process must not linger');
    assert.equal(isPidAlive(backendPid), false, 'backend process must not linger as orphan');
  } finally {
    if (socket) { try { socket.close(); } catch {} }
    if (child && child.exitCode === null) { try { child.kill(); } catch {} }
    if (backendPid && isPidAlive(backendPid)) {
      try {
        execFileSync(INSTALLED_PYTHON_EXE, ['-B', path.join(WORKBENCH_DIR, 'backend_process.py'), '--data-root', isolatedProfile, '--stop'], {
          cwd: REPO_ROOT, env, stdio: 'ignore', timeout: 20000
        });
      } catch {}
    }
    fs.rmSync(isolatedProfile, {recursive: true, force: true});
    fs.rmSync(candidateRoot, {recursive: true, force: true});
    if (backupCandidate && fs.existsSync(backupCandidate)) {
      fs.mkdirSync(path.dirname(candidateRoot), {recursive: true});
      fs.renameSync(backupCandidate, candidateRoot);
      fs.rmSync(path.dirname(backupCandidate), {recursive: true, force: true});
    } else {
      for (const dir of [path.join(REPO_ROOT, 'release', 'candidates'), path.join(REPO_ROOT, 'release')]) {
        try {
          if (fs.existsSync(dir) && fs.readdirSync(dir).length === 0) fs.rmdirSync(dir);
        } catch {}
      }
    }
  }
});

test('8. updater hardening: -I -X utf8 -B flag, friendly updating notice, clean traceback extraction, and dead-PID lock cleanup', async () => {
  const dirUpdating = makeTempDir('updater-notice-');
  const dirCrash = makeTempDir('updater-crash-');
  const dirLock = makeTempDir('updater-lock-');
  try {
    // 8a. Updating traceback triggers friendly info dialog (not error box) and passes -I -X utf8 -B.
    const updatingErr = Object.assign(
      new Error('Command failed: python.exe -I -X utf8 -B backend_process.py\nTraceback (most recent call last):\n  File "backend_process.py", line 136\n    raise RuntimeError("套图工作台正在更新，请稍后重新连接。")\nRuntimeError: 套图工作台正在更新，请稍后重新连接。\n'),
      {stderr: 'Traceback (most recent call last):\n  File "backend_process.py", line 136\n    raise RuntimeError("套图工作台正在更新，请稍后重新连接。")\nRuntimeError: 套图工作台正在更新，请稍后重新连接。\n'}
    );
    const u = runMockMain({backendUrl: 'http://127.0.0.1:1', dataDir: dirUpdating, startError: updatingErr});
    await waitFor(() => u.dialogCalls.length === 1 && u.events.includes('app.quit'), 5000, 20, 'updating info dialog');
    assert.deepEqual(u.backendCalls[0].slice(0, 4), ['-I', '-X', 'utf8', '-B']);
    assert.equal(u.errorBoxes.length, 0, 'updating state must not show scary crash error box');
    assert.equal(u.dialogCalls[0].type, 'info');
    assert.equal(u.dialogCalls[0].title, '套图工作台正在更新');
    assert.equal(u.dialogCalls[0].message, '套图工作台正在后台更新，请等待更新完成后重新打开。');
    assert.equal(u.backendCalls.filter(args => args.includes('--stop')).length, 0, 'updating state must not invoke --stop');

    // 8b. Real startup failure with Python traceback strips Command failed & Traceback lines,
    // and unrelated errors containing "正在更新" are NOT misclassified as app updating.
    const crashErr = Object.assign(
      new Error('Command failed: python.exe -I -X utf8 -B backend_process.py'),
      {stderr: 'Traceback (most recent call last):\n  File "backend_process.py", line 149\n    raise RuntimeError(...)\nRuntimeError: 正在更新缓存失败\n'}
    );
    const c = runMockMain({backendUrl: 'http://127.0.0.1:1', dataDir: dirCrash, startError: crashErr});
    await waitFor(() => c.errorBoxes.length === 1 && c.events.includes('app.quit'), 5000, 20, 'clean startup error box');
    assert.equal(c.dialogCalls.length, 0, 'cache update failure must not show updating info dialog');
    assert.equal(c.backendCalls.filter(args => args.includes('--stop')).length, 1, 'non-updating failure must still run stopBackend cleanup');
    assert.equal(c.errorBoxes[0].title, '套图工作台未能打开');
    assert.equal(c.errorBoxes[0].content, '正在更新缓存失败');
    assert.doesNotMatch(c.errorBoxes[0].content, /Command failed|Traceback/);

    // 8c. stopBackend(true) passes --for-update with current process PID and 600s TTL;
    // writeUpdateHandoffLock / bindUpdateHoldPid / clearUpdateMarkerFiles must never overwrite or delete another live PID's lock.
    const mainSrc = fs.readFileSync(MAIN_PATH, 'utf8');
    assert.match(mainSrc, /'--for-update','--update-pid',String\(process\.pid\),'--update-ttl','600','--update-phase','stopping'/);
    const {isActiveMarker, writeUpdateHandoffLock, bindUpdateHoldPid, clearUpdateMarkerFiles} = u.mainExports;
    const ownerMarker = path.join(dirUpdating, 'backend-update.json');
    fs.writeFileSync(ownerMarker, JSON.stringify({until: Date.now() / 1000 + 600, pid: process.pid, phase: 'install'}));
    const otherPid = process.pid + 999999;
    writeUpdateHandoffLock(45, 'handoff', otherPid);
    assert.equal(JSON.parse(fs.readFileSync(ownerMarker, 'utf8')).pid, process.pid, 'writeUpdateHandoffLock must not overwrite live other PID');
    bindUpdateHoldPid(otherPid, 600, 'installer', otherPid);
    assert.equal(JSON.parse(fs.readFileSync(ownerMarker, 'utf8')).pid, process.pid, 'bindUpdateHoldPid must not overwrite live other PID');
    clearUpdateMarkerFiles(otherPid);
    assert.equal(fs.existsSync(ownerMarker), true, 'clearUpdateMarkerFiles must not delete live other PID');
    clearUpdateMarkerFiles(process.pid);
    assert.equal(fs.existsSync(ownerMarker), false, 'clearUpdateMarkerFiles must delete own PID lock');

    // 8d. isActiveMarker respects live PID & legacy marker, and auto-deletes dead PID marker.
    const markerPath = path.join(dirLock, 'backend-update.json');
    fs.writeFileSync(markerPath, JSON.stringify({until: Date.now() / 1000 + 300, pid: process.pid, phase: 'installer'}));
    assert.equal(isActiveMarker(markerPath), true, 'live PID marker must remain active');

    const deadProc = spawn(process.execPath, ['-e', 'process.exit(0)'], {stdio: 'ignore'});
    await new Promise(resolve => deadProc.once('exit', resolve));
    fs.writeFileSync(markerPath, JSON.stringify({until: Date.now() / 1000 + 300, pid: deadProc.pid, phase: 'installer'}));
    assert.equal(isActiveMarker(markerPath), false, 'dead PID marker must be treated as inactive');
    assert.equal(fs.existsSync(markerPath), false, 'dead PID marker file must be auto-deleted');

    fs.writeFileSync(markerPath, JSON.stringify({until: Date.now() / 1000 + 300}));
    assert.equal(isActiveMarker(markerPath), true, 'legacy marker without PID must stay backward-compatible');
  } finally {
    fs.rmSync(dirUpdating, {recursive: true, force: true});
    fs.rmSync(dirCrash, {recursive: true, force: true});
    fs.rmSync(dirLock, {recursive: true, force: true});
  }
});

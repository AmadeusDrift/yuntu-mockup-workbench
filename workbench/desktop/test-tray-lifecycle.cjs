'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const crypto = require('node:crypto');
const {EventEmitter} = require('node:events');
const fs = require('node:fs');
const http = require('node:http');
const Module = require('node:module');
const net = require('node:net');
const os = require('node:os');
const path = require('node:path');
const vm = require('node:vm');
const {spawn, execFileSync} = require('node:child_process');

const DESKTOP_DIR = __dirname;
const WORKBENCH_DIR = path.resolve(DESKTOP_DIR, '..');
const REPO_ROOT = path.resolve(DESKTOP_DIR, '../..');
const MAIN_PATH = path.join(DESKTOP_DIR, 'main.cjs');
const PRELOAD_PATH = path.join(DESKTOP_DIR, 'preload.cjs');
const PACKAGE_PATH = path.join(DESKTOP_DIR, 'package.json');
const BUILD_PATH = path.join(DESKTOP_DIR, 'build.py');
const WINDOW_CONTROLS_PATH = path.join(WORKBENCH_DIR, 'web', 'window-controls.js');

const INSTALLED_APP = path.join(process.env.LOCALAPPDATA || '', 'Programs', 'YuntuMockupWorkbench', 'resources', 'app');
const INSTALLED_PYTHON = path.join(INSTALLED_APP, 'python');
const INSTALLED_PYTHON_EXE = path.join(INSTALLED_PYTHON, 'runtime', 'python.exe');
const INSTALLED_MCP_VENDOR = path.join(INSTALLED_APP, 'mcp-vendor');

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
  iconMissing = false,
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
    getVersion() { return '1.5.0'; },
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
          if (stopError) {
            events.push('backend.stop.error');
            cb(stopError);
          } else {
            events.push('backend.stop.done');
            cb(null, {stdout: JSON.stringify({ok: true}), stderr: ''});
          }
        }, stopDelayMs);
      } else if (args.includes('--resolve-data-root')) {
        cb(null, {stdout: JSON.stringify({dataRoot: dataDir}), stderr: ''});
      } else {
        events.push('backend.start');
        cb(null, {stdout: JSON.stringify({url: backendUrl, pid: 999999, instanceId: 'a'.repeat(32)}), stderr: ''});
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
    return originalLoad.call(this, request, parent, isMain);
  };
  try {
    require(MAIN_PATH);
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
    get quitCalls() { return quitCalls; },
    trustedEvent() {
      const win = windows[0];
      return {sender: win.webContents, senderFrame: {url: backendUrl + '/'}};
    }
  };
}

test('1. static syntax checks and package version 1.5.0', () => {
  for (const file of [MAIN_PATH, PRELOAD_PATH, WINDOW_CONTROLS_PATH]) {
    execFileSync(process.execPath, ['--check', file], {stdio: 'pipe'});
  }
  if (fs.existsSync(INSTALLED_PYTHON_EXE)) {
    execFileSync(INSTALLED_PYTHON_EXE, ['-I', '-B', '-m', 'py_compile', BUILD_PATH], {stdio: 'pipe'});
  }
  const pkg = JSON.parse(fs.readFileSync(PACKAGE_PATH, 'utf8'));
  assert.equal(pkg.name, 'yuntu-mockup-workbench');
  assert.equal(pkg.version, '1.5.0');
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

  // Verify window-controls.js renders the close button tooltip and aria-label.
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
    window: {desktop: {window: {state: async () => ({maximized: false, version: '1.5.0'}), action: async () => {}, onState: () => () => {}}}},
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

test('3. tray lifecycle: close hides to tray, balloon once, click restores, dynamic status updates, active-task quit confirm & zero-skip stopBackend', async () => {
  let progressPayload = {task: {status: 'idle'}, nasTransfers: false, cloudTransfers: false, nasCleanups: 0, renderEngine: 'rust'};
  const server = http.createServer((req, res) => {
    res.setHeader('Content-Type', 'application/json');
    if (req.url === '/api/progress' || req.url === '/api/state') {
      res.end(JSON.stringify(progressPayload));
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
    assert(tray, 'tray should be created even when app.ico is unavailable');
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
    await mock.ipcHandlers.get('window-action')(mock.trustedEvent(), 'close');
    assert.equal(win.isVisible(), false, 'closing window hides it instead of destroying');
    assert.equal(win.isDestroyed(), false);
    assert.equal(tray.isDestroyed(), false);
    assert.equal(tray.balloons.length, 1, 'first hide triggers balloon');
    assert.match(tray.balloons[0].title, /托盘/);
    assert.equal(mock.quitCalls, 0);
    assert.equal(mock.backendCalls.filter(args => args.includes('--stop')).length, 0);

    // Click tray icon restores and focuses window; second close hides without duplicate balloon.
    win.minimize();
    tray.emit('click');
    assert.equal(win.isMinimized(), false);
    assert.equal(win.isVisible(), true);
    assert(win.focused >= 1);

    win.close();
    assert.equal(win.isVisible(), false);
    assert.equal(tray.balloons.length, 1, 'subsequent hide does not spam balloons');

    // Dynamic status updates from /api/progress.
    progressPayload = {task: {status: 'running'}, nasTransfers: false, cloudTransfers: false, nasCleanups: 0, renderEngine: 'rust'};
    win.close(); // triggers refreshTrayStatus
    await waitFor(() => tray.contextMenu.items[1].label === '状态：套图中…', 3000, 20, 'tray running status');
    assert.equal(tray.contextMenu.items[1].enabled, false);

    progressPayload = {task: {status: 'idle'}, nasTransfers: false, cloudTransfers: true, nasCleanups: 0, renderEngine: 'rust'};
    win.close();
    await waitFor(() => tray.contextMenu.items[1].label === '状态：上传中…', 3000, 20, 'tray uploading status');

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
    res.end(JSON.stringify({task: {status: 'idle'}, nasTransfers: false, cloudTransfers: false, nasCleanups: 0}));
  });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  const backendUrl = `http://127.0.0.1:${server.address().port}`;
  const dataDirA = makeTempDir('tray-before-quit-');
  const dataDirB = makeTempDir('tray-quit-on-close-');

  try {
    // 4a. Direct app.quit() triggers before-quit -> stopBackend -> tray.destroy -> app.quit.
    const a = runMockMain({backendUrl, dataDir: dataDirA, stopDelayMs: 20});
    await waitFor(() => a.windows[0] && a.windows[0].webContents.getURL() === backendUrl + '/', 5000, 20, 'a loaded');
    a.app.quit();
    await waitFor(() => a.events.includes('backend.stop.done') && a.trays[0].isDestroyed(), 5000, 20, 'before-quit stopped backend');
    assert.equal(a.backendCalls.filter(args => args.includes('--stop')).length, 1);

    // 4b. --quit-on-close triggers full quitApplication on window close (without bypassing stopBackend).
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

test('5. installUpdate enforces 45s hard timeout and rolls back installInFlight cleanly', async () => {
  const source = fs.readFileSync(MAIN_PATH, 'utf8').split('async function installUpdate() {')[1].split('\nfunction api(')[0];
  let fakeNow = 1_700_000_000_000;
  let statePolls = 0;
  let stopped = 0;
  let spawned = 0;

  const updater = {
    busy: false,
    state: {status: 'ready'},
    verifiedInstaller: async () => '/fake/installer.exe',
    set(next) { this.state = next; }
  };

  const context = {
    updater,
    installInFlight: false,
    closing: false,
    exiting: false,
    app: {getPath: () => '/program/app.exe', quit() {}},
    dataRoot: '/profile',
    path,
    window: {destroy() {}},
    dialog: {showMessageBox: async () => ({response: 0}), showErrorBox() {}},
    api: async route => {
      if (route === '/api/control') return {ok: true};
      statePolls++;
      return {task: {status: 'stopping'}, nasTransfers: false, cloudTransfers: false, nasCleanups: 0};
    },
    stopBackend: async () => { stopped++; },
    spawn: () => { spawned++; return {once() {}, unref() {}}; },
    Date: {now: () => fakeNow},
    setTimeout: (fn, ms) => { fakeNow += ms; queueMicrotask(fn); }
  };

  vm.createContext(context);
  vm.runInContext('async function installUpdate() {' + source, context);

  await context.installUpdate();
  assert.equal(context.installInFlight, false, 'installInFlight must roll back after timeout');
  assert.equal(context.closing, false, 'closing must remain false on timeout');
  assert.equal(stopped, 0, 'stopBackend must not be called after timeout');
  assert.equal(spawned, 0, 'installer must not be spawned after timeout');
  assert.equal(updater.state.status, 'error');
  assert.match(updater.state.message, /45\s*秒/);
  assert.match(updater.state.message, /超时/);
  assert(statePolls >= 180, `expected polling over 45s (~180 polls), got ${statePolls}`);
});

test('6. build.py validates --python-from, tracks workbench/native DLLs, builds candidate 1.5.0 and passes live Electron tray/quit zero-orphan E2E', {timeout: 240000}, async () => {
  assert(fs.existsSync(INSTALLED_PYTHON_EXE), `Portable python required at ${INSTALLED_PYTHON_EXE}`);
  assert(fs.existsSync(INSTALLED_MCP_VENDOR), `MCP vendor required at ${INSTALLED_MCP_VENDOR}`);

  const env = {...process.env, MOCKUP_RUNTIME_ROOT: INSTALLED_PYTHON, PYTHONIOENCODING: 'utf-8'};

  // 6a. Invalid --python-from should fail cleanly with a clear error message.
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

  // 6b. Unit check: build.py source tracking covers workbench/native/*.dll.
  const nativeCheck = execFileSync(INSTALLED_PYTHON_EXE, ['-B', '-c', [
    'import importlib.util, json, pathlib',
    `spec = importlib.util.spec_from_file_location("desktop_build_mod", r"${BUILD_PATH}")`,
    'mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)',
    'assert mod.VERSION == "1.5.0"',
    'assert mod.is_tracked_source(pathlib.Path("native/htc_native_core.dll")) is True',
    'assert mod.is_tracked_source(pathlib.Path("native/manifest.json")) is True',
    'assert mod.is_tracked_source(pathlib.Path("core/extra.dll")) is True',
    'assert mod.is_tracked_source(pathlib.Path("data/templates.json")) is False',
    'print(json.dumps({"version": mod.VERSION, "ok": True}))'
  ].join('\n')], {cwd: REPO_ROOT, env, encoding: 'utf8', stdio: 'pipe'});
  assert.equal(JSON.parse(nativeCheck.trim()).ok, true);

  // 6c. Real candidate portable build -> verify manifest -> launch real Electron exe -> verify close-to-tray & window.quit() zero-orphan exit.
  const candidateRoot = path.join(REPO_ROOT, 'release', 'candidates', '1.5.0');
  const stageDir = path.join(candidateRoot, '套图工作台-v1.5.0');
  const exePath = path.join(stageDir, '套图工作台.exe');
  const isolatedProfile = makeTempDir('electron-live-profile-');
  let child = null;
  let backendPid = null;
  let socket = null;

  try {
    // Seed a stale file to verify --candidate clean rebuild removes leftovers.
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

    const manifestPath = path.join(stageDir, 'resources', 'app', 'install-manifest.json');
    const buildMetaPath = path.join(candidateRoot, 'desktop-build.json');
    const manifest = JSON.parse(fs.readFileSync(manifestPath, 'utf8'));
    const buildMeta = JSON.parse(fs.readFileSync(buildMetaPath, 'utf8'));
    assert.equal(manifest.version, '1.5.0');
    assert.equal(buildMeta.version, '1.5.0');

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
    // Clean empty release/candidates and release if nothing else remains.
    for (const dir of [path.join(REPO_ROOT, 'release', 'candidates'), path.join(REPO_ROOT, 'release')]) {
      try {
        if (fs.existsSync(dir) && fs.readdirSync(dir).length === 0) fs.rmdirSync(dir);
      } catch {}
    }
  }
});

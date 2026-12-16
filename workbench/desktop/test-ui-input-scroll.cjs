'use strict';
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const assert = require('node:assert/strict');
const {test} = require('node:test');

function bootApp() {
  const events = new Map();
  const timers = new Map();
  const requests = [];
  let timerId = 0;
  let renderPageCalls = 0;
  const elements = new Map();

  function makeEl(extra = {}) {
    return {
      dataset: {},
      style: {},
      value: '',
      checked: false,
      disabled: false,
      textContent: '',
      innerHTML: '',
      classList: {toggle() {}, add() {}, remove() {}},
      addEventListener(type, fn) {
        if (!events.has(type)) events.set(type, []);
        events.get(type).push(fn);
      },
      querySelector() { return null; },
      querySelectorAll() { return []; },
      closest() { return null; },
      contains() { return false; },
      matches() { return false; },
      hasAttribute() { return false; },
      getAttribute() { return null; },
      setAttribute() {},
      focus() {},
      reportValidity() { return true; },
      ...extra,
    };
  }

  const rootEl = makeEl();
  const summarySmall = makeEl();
  const widthInput = makeEl({dataset: {setting: 'width'}, value: '1000', type: 'number', tagName: 'INPUT'});
  const heightInput = makeEl({dataset: {setting: 'height'}, value: '1000', type: 'number', tagName: 'INPUT'});
  const scopeHost = makeEl();
  const qualityHost = makeEl();

  elements.set('#app', rootEl);
  elements.set('#advanced-settings > summary small', summarySmall);
  elements.set('[data-setting="width"]', widthInput);
  elements.set('[data-setting="height"]', heightInput);
  elements.set('#scene-scope-fields', scopeHost);
  elements.set('#scene-quality-fields', qualityHost);

  const sandbox = {
    console, structuredClone, JSON, Map, Set, Promise, Date, Number, Math, Boolean, String, Array,
    Uint8ClampedArray, AbortController, AbortSignal,
    window: {addEventListener() {}},
    document: {
      addEventListener() {},
      querySelector(sel) { return elements.get(sel) || rootEl; },
      querySelectorAll() { return []; },
      activeElement: null,
    },
    setTimeout(fn, delay) {
      const id = ++timerId;
      timers.set(id, {fn, delay});
      return id;
    },
    clearTimeout(id) { timers.delete(id); },
    Image: class {
      set src(v) {
        this.url = v;
        this.complete = true;
        this.naturalWidth = 16;
        this.naturalHeight = 16;
        queueMicrotask(() => this.onload?.());
      }
    },
    fetch() { throw Error('Unexpected bootstrap fetch'); },
  };

  const ctx = vm.createContext(sandbox);
  const run = (code) => vm.runInContext(code, ctx);
  const file = path.join(__dirname, '../web/app.js');
  const appSource = fs.readFileSync(file, 'utf8').replace(/^import \{([\w, ]+)\} from '(\.\/[\w-]+\.js)';\r?$/gm, (_line, names, mod) => {
    const src = fs.readFileSync(path.resolve(path.dirname(file), mod), 'utf8')
      .replace(/^import \{splitNotice\} from '\.\/nas-export\.js';\r?$/m, '')
      .replace(/^export (?=function |const )/gm, '');
    return 'const {' + names + '}=(()=>{' + src + ';return {' + names + '};})();';
  });

  run(appSource.replace(/\npoll\(\);\r?\n/, '\n'));
  sandbox.__countRenderPage = () => { renderPageCalls += 1; };
  sandbox.send = (url, body, signal) => {
    let resolve, reject;
    const promise = new Promise((yes, no) => { resolve = yes; reject = no; });
    requests.push({url, body, signal, resolve, reject});
    return promise;
  };
  run(`
    const realUpdateLocks = updateLocks, realRefresh = refresh, realRenderPage = renderPage;
    paintEditor = () => {};
    renderTask = () => {};
    notify = (msg, err) => { lastToast = {msg, err}; };
    let lastToast = null;
    renderPage = () => { __countRenderPage(); };
    request = (url, body, signal) => send(url, body, signal);
    connected = true;
    initialized = true;
    editorEnabled = true;
    workflowStep = 4;
    selectedId = 'tpl-1';
    selectedIds = new Set(['tpl-1']);
    source = 'A.png';
    input = 'artworks';
    settings.width = 1000;
    settings.height = 1000;
    customSize = {width: 1000, height: 1000};
    state = {
      templates: [{id: 'tpl-1', digest: 'v1', scenes: [{id: '1', name: '1', mode: 'replace', targets: ['p'], artwork_roles: {}}]}],
      task: {status: 'idle'},
      history: [],
      cache: {bytes: 100},
    };
    editorImage = {complete: true, naturalWidth: 16};
    editorBase = {url: 'base', stage_width: 100, stage_height: 100};
    editorBaseKey = editorKey();
    editorObservedKey = currentPreviewKey();
    catalogSignature = stateSignature();
  `);

  function dispatch(type, target) {
    for (const fn of events.get(type) || []) fn({target});
  }

  return {
    run, ctx, events, timers, requests, elements, dispatch, makeEl,
    get renderPageCalls() { return renderPageCalls; },
    async drain() { for (let i = 0; i < 8; i++) await Promise.resolve(); },
  };
}

test('export-only numeric settings never trigger preview requests or fail intermediate typing', () => {
  const b = bootApp();
  const beforeKey = b.run('currentPreviewKey()');

  const field = b.makeEl({
    type: 'number',
    tagName: 'INPUT',
    dataset: {setting: 'width'},
    value: '',
  });
  for (const typed of ['', '1', '12', '120', '1200']) {
    field.value = typed;
    b.dispatch('input', field);
  }

  assert.equal(b.run('settings.width'), 1200);
  assert.equal(b.run('customSize.width'), 1200);
  assert.equal(b.run('currentPreviewKey()'), beforeKey, 'width must not invalidate preview pixel key');
  assert.equal(b.run('editorPending'), false, 'width typing must not queue preview');
  assert.equal(b.renderPageCalls, 0, 'width typing must never call renderPage');
  assert.match(b.elements.get('#advanced-settings > summary small').textContent, /1200 × 1000/);

  // Verify intermediate cleared/too-small values are rejected by validateSettings (no 400 POST)
  field.value = '';
  b.dispatch('input', field);
  assert.equal(Number.isNaN(b.run('settings.width')), true);
  assert.throws(() => b.run('validateSettings()'), /16–8192/);

  field.value = '1';
  b.dispatch('input', field);
  assert.throws(() => b.run('validateSettings()'), /16–8192/);

  // Verify quality, ppi, height, limit also never queue preview
  for (const [key, val] of [['quality', '85'], ['height', '1500'], ['ppi', '300']]) {
    const f = b.makeEl({type: 'number', tagName: 'INPUT', dataset: {setting: key}, value: val});
    b.dispatch('input', f);
    b.dispatch('change', f);
  }
  const limitField = b.makeEl({type: 'number', tagName: 'INPUT', dataset: {model: 'limit'}, value: '20'});
  b.dispatch('input', limitField);
  b.dispatch('change', limitField);

  assert.equal(b.run('editorPending'), false);
  assert.equal(b.requests.filter(r => r.url === '/api/preview' || r.url === '/api/editor').length, 0);
  assert.equal(b.renderPageCalls, 0);
});

test('original-size and export_scope toggles update locally without destructive renderPage', () => {
  const b = bootApp();
  const origBox = b.makeEl({
    type: 'checkbox',
    tagName: 'INPUT',
    checked: true,
    hasAttribute: (name) => name === 'data-original-size',
  });
  b.dispatch('change', origBox);
  assert.equal(b.run('settings.width'), 0);
  assert.equal(b.run('settings.height'), 0);
  assert.equal(b.renderPageCalls, 0);
  assert.match(b.elements.get('#advanced-settings > summary small').textContent, /原尺寸/);

  origBox.checked = false;
  b.dispatch('change', origBox);
  assert.equal(b.run('settings.width'), 1000);
  assert.equal(b.run('settings.height'), 1000);
  assert.equal(b.elements.get('[data-setting="width"]').value, '1000');
  assert.equal(b.renderPageCalls, 0);

  const scopeSel = b.makeEl({tagName: 'SELECT', dataset: {setting: 'export_scope'}, value: 'selected'});
  b.dispatch('input', scopeSel);
  b.dispatch('change', scopeSel);
  assert.equal(b.renderPageCalls, 0);
  assert.match(b.elements.get('#advanced-settings > summary small').textContent, /勾选印花/);
});

test('step 4 form inputs stay editable while a background editor preview is in flight', () => {
  const b = bootApp();
  const step4Input = b.makeEl({
    tagName: 'INPUT',
    dataset: {setting: 'width'},
    closest: (sel) => sel === '[data-step-panel="4"]' ? {} : null,
    matches: (sel) => sel === 'input,select',
    hasAttribute: (name) => name === 'data-dimension',
  });
  const batchButton = b.makeEl({
    tagName: 'BUTTON',
    dataset: {action: 'batch'},
    closest: () => null,
    matches: () => false,
    hasAttribute: () => false,
  });
  b.ctx.document.querySelectorAll = (sel) => sel === '[data-edit]' ? [step4Input, batchButton] : [];

  b.run('editorFlight = {taskId: "p1", accepted: true}; realUpdateLocks();');
  assert.equal(step4Input.disabled, false, 'step 4 numeric input must not blur/disable during editorFlight');
  assert.equal(batchButton.disabled, true, 'batch submit button remains locked during editorFlight');
});

test('workbench polling ignores cache/history mutations and never rebuilds while input is focused', async () => {
  const b = bootApp();
  const activeInput = b.makeEl({tagName: 'INPUT', matches: (sel) => sel.includes('input')});
  b.ctx.document.activeElement = activeInput;

  // Poll 1: cache & history changed, templates unchanged -> must NOT call renderPage even without focus
  b.ctx.document.activeElement = null;
  let p = b.run('realRefresh()');
  assert.equal(b.requests[0].url, '/api/state');
  b.requests[0].resolve({
    snapshot_id: 2,
    templates: b.run('state.templates'),
    history: [{id: 'h1', status: 'done'}],
    cache: {bytes: 99999},
    task: {status: 'idle'},
  });
  await p;
  assert.equal(b.renderPageCalls, 0, 'workbench must not rebuild on cache/history poll updates');

  // Poll 2: templates changed while input IS focused -> must NOT call renderPage
  b.ctx.document.activeElement = activeInput;
  p = b.run('realRefresh()');
  b.requests[1].resolve({
    snapshot_id: 3,
    templates: [{id: 'tpl-1', digest: 'v2', scenes: [{id: '1', name: '1', mode: 'replace', targets: ['p'], artwork_roles: {}}]}],
    history: [],
    cache: {bytes: 99999},
    task: {status: 'idle'},
  });
  await p;
  assert.equal(b.renderPageCalls, 0, 'focused input must block background renderPage');
});

test('paintQualityFields preserves unchanged DOM so blurring a placement input never swallows a click', () => {
  const b = bootApp();
  b.run('workflowStep = 3; renderPlacementEditor();');
  const qHost = b.elements.get('#scene-quality-fields');
  let writes = 0;
  Object.defineProperty(qHost, 'innerHTML', {
    get() { return this._html || ''; },
    set(v) { writes += 1; this._html = v; },
  });
  b.run('paintQualityFields();');
  assert.equal(writes, 0, 'unchanged quality fields markup must not rewrite innerHTML');
});

test('CSS prevents sr-only and absolute children from inflating document scrollHeight', () => {
  const studioCss = fs.readFileSync(path.join(__dirname, '../web/studio.css'), 'utf8');
  const v15Css = fs.readFileSync(path.join(__dirname, '../web/studio-v15.css'), 'utf8');

  assert.match(studioCss, /\.workspace\{[^}]*position:relative/);
  assert.match(studioCss, /\.editor-panel,\.preview-panel\{[^}]*position:relative/);
  assert.match(studioCss, /\.setting-section\{[^}]*position:relative/);
  assert.match(studioCss, /\.sr-only\{[^}]*top:0;left:0;width:1px!important;height:1px!important;min-width:0!important;min-height:0!important/);

  assert.match(v15Css, /\.v15-engine-panel\s*\{[^}]*position:\s*relative/);
  assert.match(v15Css, /\.v15-form\s+select\.sr-only,\s*\.sr-only\s*\{[^}]*height:\s*1px\s*!important/);
});

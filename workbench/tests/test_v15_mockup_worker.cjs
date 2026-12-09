'use strict';
const assert = require('node:assert/strict');
const crypto = require('node:crypto');
const fs = require('node:fs');
const http = require('node:http');
const https = require('node:https');
const os = require('node:os');
const path = require('node:path');
const { spawn } = require('node:child_process');
const { DatabaseSync } = require('node:sqlite');

const ROOT = path.resolve(__dirname, '..');
const WORKER_SRC_PATH = path.join(ROOT, 'desktop', 'mockup-worker.cjs');
const UPLOAD_BUNDLE_PATH = path.join(ROOT, 'cloud-runtime', 'upload.cjs');
const config = require(path.join(ROOT, 'cloud-runtime', 'server.json'));
const uploader = require(UPLOAD_BUNDLE_PATH);

function sha256(buf) {
  return crypto.createHash('sha256').update(buf).digest('hex');
}

function makeBatchFixture(baseDir, exportId, contents, { touchBeforeRead = false, tamperBeforeRead = false } = {}) {
  const batchDir = path.join(baseDir, exportId);
  const imagesDir = path.join(batchDir, 'images');
  fs.mkdirSync(imagesDir, { recursive: true });

  const db = new DatabaseSync(path.join(batchDir, 'spool.sqlite3'));
  db.exec(`
    CREATE TABLE identity(export TEXT PRIMARY KEY, batch TEXT NOT NULL, seal TEXT);
    CREATE TABLE files(number INTEGER PRIMARY KEY, file TEXT, sku TEXT, slot INTEGER,
      sha TEXT, dev TEXT, ino TEXT, size INTEGER, modified INTEGER,
      phase TEXT NOT NULL DEFAULT 'local', tomb TEXT);
    CREATE TABLE cloud_arrivals(seq INTEGER PRIMARY KEY, number INTEGER UNIQUE);
  `);
  const batchId = 'batch-' + exportId;
  db.prepare('INSERT INTO identity(export, batch) VALUES(?, ?)').run(exportId, batchId);

  const items = [];
  const files = [];
  for (let i = 0; i < contents.length; i++) {
    const number = i + 1;
    const buf = Buffer.from(contents[i]);
    const digest = sha256(buf);
    const imgPath = path.join(imagesDir, `${number}.jpg`);
    fs.writeFileSync(imgPath, buf);
    const st = fs.lstatSync(imgPath, { bigint: true });
    const rel = `001/0${number}.jpg`;
    db.prepare(
      'INSERT INTO files(number,file,sku,slot,sha,dev,ino,size,modified) VALUES(?,?,?,?,?,?,?,?,?)'
    ).run(number, rel, '001', number, digest, String(st.dev), String(st.ino), Number(st.size), st.mtimeNs);
    db.prepare('INSERT INTO cloud_arrivals(number) VALUES(?)').run(number);
    items.push({ file: rel, sku: '001', slot: number, sha256: digest });
    files.push({ number, imgPath, buf, digest, rel });
  }
  db.close();

  fs.writeFileSync(path.join(batchDir, 'items.json'), JSON.stringify(items), 'utf8');
  fs.writeFileSync(
    path.join(batchDir, 'upload-plan.json'),
    JSON.stringify({
      exportId,
      batchId,
      owner: 'mockup-psd',
      operatorId: 'mockup-psd',
      groupId: 'mockup-carousel',
      groupLabel: 'PSD 套图',
      product: 'v15-test',
      archiveDate: '2026-12-09',
      slots: [contents.length],
      artworks: 1,
      imageCount: contents.length,
    }),
    'utf8'
  );

  if (touchBeforeRead) {
    const later = new Date(Date.now() + 60_000);
    fs.utimesSync(files[0].imgPath, later, later);
  }
  if (tamperBeforeRead) {
    const tampered = Buffer.from(files[0].buf);
    tampered[tampered.length - 1] ^= 0xff;
    assert.equal(tampered.length, files[0].buf.length);
    fs.writeFileSync(files[0].imgPath, tampered);
    const later = new Date(Date.now() + 120_000);
    fs.utimesSync(files[0].imgPath, later, later);
  }

  return { batchDir, files };
}

function startMockCloudServer(hooks = {}) {
  const registered = new Map();
  const packShaByLeader = new Map();
  const packMembersByLeader = new Map();
  const puts = [];

  const server = http.createServer(async (req, res) => {
    const chunks = [];
    for await (const chunk of req) chunks.push(chunk);
    const raw = Buffer.concat(chunks);
    const url = new URL(req.url, 'http://127.0.0.1');

    const json = (status, body) => {
      res.writeHead(status, { 'Content-Type': 'application/json' });
      res.end(JSON.stringify(body));
    };

    try {
      if (req.method === 'PUT' && url.pathname.startsWith('/put/')) {
        puts.push({ path: url.pathname, size: raw.length, headers: req.headers });
        res.writeHead(200);
        res.end();
        return;
      }

      const body = raw.length ? JSON.parse(raw.toString('utf8')) : undefined;

      if (url.pathname === '/api/uploads/activity') {
        return json(200, { ok: true });
      }
      if (url.pathname === '/api/tasks' && req.method === 'POST') {
        if (hooks.onCreateTask) await hooks.onCreateTask(body);
        return json(200, { task: { id: 'task-v15', sourceClient: 'mockup' } });
      }
      if (url.pathname === '/api/tasks/task-v15/files' && req.method === 'POST') {
        const out = body.files.map((f) => {
          const fid = 'fid_' + f.clientId;
          const record = {
            id: fid,
            clientId: f.clientId,
            taskId: 'task-v15',
            groupId: 'mockup-carousel',
            relativePath: f.relativePath,
            sha256: f.sha256,
            size: f.size,
            status: 'pending',
          };
          registered.set(fid, record);
          return record;
        });
        return json(200, { files: out });
      }
      if (url.pathname === '/api/tasks/task-v15/packs' && req.method === 'POST') {
        for (const pack of body.packs) {
          const leaderId = pack.members[0].fileId;
          packShaByLeader.set(leaderId, pack.sha256);
          packMembersByLeader.set(leaderId, pack.members.map((m) => m.fileId));
        }
        return json(200, { ok: true });
      }
      if (url.pathname === '/api/tasks/task-v15/upload-leases' && req.method === 'POST') {
        const grants = (body.fileIds || []).map((fid) => {
          const packSha = packShaByLeader.get(fid);
          return {
            fileId: fid,
            leaseId: 'lease_' + fid,
            uploadUrl: `https://${config.uploadHost}/test/${fid}?X-Amz-Signature=mock&X-Amz-SignedHeaders=content-type%3Bx-amz-checksum-sha256`,
            expiresAt: new Date(Date.now() + 600_000).toISOString(),
            headers: {
              'content-type': 'application/octet-stream',
              'x-amz-checksum-sha256': Buffer.from(packSha, 'hex').toString('base64'),
            },
          };
        });
        const receipts = (body.uploaded || []).map((u) => ({ fileId: u.fileId }));
        return json(200, {
          quota: 4,
          globalUsed: 0,
          globalLimit: 20,
          uploadingDevices: 1,
          unavailable: [],
          receipts,
          grants,
        });
      }
      if (url.pathname === '/api/tasks/task-v15/confirm-uploads' && req.method === 'POST') {
        const confirmed = [];
        const retry = [];
        const uploadedPaths = new Set(puts.map((p) => p.path));
        for (const leaderId of body.fileIds || []) {
          if (!uploadedPaths.has('/put/test/' + leaderId)) {
            retry.push(leaderId);
            continue;
          }
          const members = packMembersByLeader.get(leaderId) || [leaderId];
          for (const fid of members) {
            const rec = registered.get(fid);
            rec.status = 'success';
            rec.url = `${config.apiBase}/img/${fid}`;
            confirmed.push({ ...rec });
          }
        }
        return json(200, { retry, files: confirmed });
      }
      if (/^\/api\/files\/[^/]+\/(release|fail)$/.test(url.pathname)) {
        return json(200, { ok: true });
      }
      return json(404, { error: 'Unhandled mock route: ' + req.method + ' ' + url.pathname });
    } catch (err) {
      return json(500, { error: String(err) });
    }
  });

  return new Promise((resolve) => {
    server.listen(0, '127.0.0.1', () => {
      resolve({
        server,
        port: server.address().port,
        puts,
        close: () => new Promise((done) => server.close(done)),
      });
    });
  });
}

function installLoopbackHooks(port) {
  const base = 'http://127.0.0.1:' + port;
  const origFetch = global.fetch;
  const origHttpsRequest = https.request;

  global.fetch = (url, opts) => {
    const u = new URL(url);
    assert.equal(u.origin, config.apiBase, 'Unexpected API origin: ' + u.origin);
    return origFetch(base + u.pathname + u.search, opts);
  };
  https.request = (url, opts, cb) => {
    const u = new URL(url);
    assert.equal(u.host, config.uploadHost, 'Unexpected upload host: ' + u.host);
    const req = http.request(base + '/put' + u.pathname, opts, cb);
    req.on('socket', (s) => s.once('connect', () => s.emit('secureConnect')));
    return req;
  };

  return () => {
    global.fetch = origFetch;
    https.request = origHttpsRequest;
  };
}

function assertSourceAndBundleSync() {
  for (const [label, filePath] of [
    ['mockup-worker.cjs', WORKER_SRC_PATH],
    ['upload.cjs', UPLOAD_BUNDLE_PATH],
  ]) {
    const src = fs.readFileSync(filePath, 'utf8');
    assert.ok(src.includes('fs.fsyncSync(fd)'), `${label} must fsync urls.tmp before rename`);
    assert.ok(src.includes('hashFileSync'), `${label} must include sync SHA-256 fallback in read()`);
    assert.ok(src.includes('hashFileAsync'), `${label} must include async SHA-256 fallback in source()`);
    const workerSection = label === 'upload.cjs' ? src.slice(src.indexOf('mockup-worker.cjs')) : src;
    const lstatSyncCalls = workerSection.match(/fs\.lstatSync\([^)]*\)/g) || [];
    assert.ok(lstatSyncCalls.length >= 1, `${label} read() must call fs.lstatSync`);
    for (const call of lstatSyncCalls) {
      assert.ok(call.includes('bigint'), `${label} every lstatSync call must use bigint: true, got: ${call}`);
    }
    assert.ok(workerSection.includes('after.mtimeNs !== st.mtimeNs'), `${label} read() must re-check lstatSync after hash fallback`);
  }
}

async function testHelpersAndFsyncOrder(tmpDir) {
  const probe = path.join(tmpDir, 'probe.bin');
  fs.writeFileSync(probe, Buffer.from('v15-probe-bytes'));
  const stNum = fs.lstatSync(probe);
  const stBig = fs.lstatSync(probe, { bigint: true });
  assert.equal(uploader.toMtimeMs(stBig.mtimeNs), stNum.mtimeMs, 'toMtimeMs must match Number lstat mtimeMs bit-for-bit');
  assert.equal(uploader.hashFileSync(probe), sha256(Buffer.from('v15-probe-bytes')));
  assert.equal(await uploader.hashFileAsync(probe), sha256(Buffer.from('v15-probe-bytes')));

  const events = [];
  const origFsync = fs.fsyncSync;
  const origRename = fs.renameSync;
  fs.fsyncSync = (fd) => {
    events.push('fsync');
    return origFsync.call(fs, fd);
  };
  fs.renameSync = (from, to) => {
    events.push('rename');
    return origRename.call(fs, from, to);
  };
  try {
    const tmpFile = path.join(tmpDir, 'urls.tmp');
    const dstFile = path.join(tmpDir, 'urls.json');
    uploader.writeJsonDurable(tmpFile, dstFile, { exportId: 'a'.repeat(32), rows: [{ number: 1 }] });
    assert.deepEqual(events, ['fsync', 'rename'], 'fsyncSync must happen strictly before renameSync');
    assert.equal(fs.existsSync(tmpFile), false, 'urls.tmp should be moved');
    assert.deepEqual(JSON.parse(fs.readFileSync(dstFile, 'utf8')), { exportId: 'a'.repeat(32), rows: [{ number: 1 }] });
  } finally {
    fs.fsyncSync = origFsync;
    fs.renameSync = origRename;
  }
}

async function runScenario(tmpDir, name, opts) {
  const mock = await startMockCloudServer(opts.hooks);
  const restoreNet = installLoopbackHooks(mock.port);
  const origLog = console.log;
  console.log = () => {};
  const fsyncCalls = [];
  const origFsync = fs.fsyncSync;
  fs.fsyncSync = (fd) => {
    fsyncCalls.push(fd);
    return origFsync.call(fs, fd);
  };
  try {
    const auth = { token: 'v15-token', owner: 'mockup-psd', deviceId: 'v15-device' };
    if (opts.expectError) {
      await assert.rejects(() => uploader.uploadBatch(opts.batchDir, auth), opts.expectError, `${name} should reject`);
    } else {
      await uploader.uploadBatch(opts.batchDir, auth);
      assert.ok(fsyncCalls.length >= 1, `${name} must fsync urls.tmp`);
      const receipt = JSON.parse(fs.readFileSync(path.join(opts.batchDir, 'urls.json'), 'utf8'));
      assert.equal(receipt.exportId, path.basename(opts.batchDir));
      assert.equal(receipt.rows.length, opts.expectedRows);
      assert.ok(mock.puts.length >= 1, `${name} must upload to mock storage`);
    }
  } finally {
    fs.fsyncSync = origFsync;
    console.log = origLog;
    restoreNet();
    await mock.close();
  }
}

async function main() {
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), 'v15-worker-'));
  try {
    assertSourceAndBundleSync();
    await testHelpersAndFsyncOrder(tmpDir);

    const payload = [Buffer.from('\xff\xd8\xff\xe0v15-img-01\xff\xd9'), Buffer.from('\xff\xd8\xff\xe0v15-img-02\xff\xd9')];

    // Scenario A: mtimeNs changed before read(), bytes identical -> SHA-256 fallback passes
    const scenA = makeBatchFixture(tmpDir, 'a'.repeat(32), payload, { touchBeforeRead: true });
    await runScenario(tmpDir, 'read-mtime-fallback-pass', { batchDir: scenA.batchDir, expectedRows: 2 });

    // Scenario B: same size, different bytes before read() -> SHA-256 mismatch rejects
    const scenB = makeBatchFixture(tmpDir, 'b'.repeat(32), payload, { tamperBeforeRead: true });
    await runScenario(tmpDir, 'read-tamper-reject', { batchDir: scenB.batchDir, expectError: /本批成品已被替换/ });

    // Scenario C: mtime changed AFTER read() and BEFORE source(id), bytes identical -> async SHA-256 fallback passes
    const scenC = makeBatchFixture(tmpDir, 'c'.repeat(32), payload);
    await runScenario(tmpDir, 'source-mtime-fallback-pass', {
      batchDir: scenC.batchDir,
      expectedRows: 2,
      hooks: {
        onCreateTask: () => {
          const later = new Date(Date.now() + 90_000);
          fs.utimesSync(scenC.files[1].imgPath, later, later);
        },
      },
    });

    // Scenario D: same size, different bytes AFTER read() and BEFORE source(id) -> async SHA-256 rejects
    const scenD = makeBatchFixture(tmpDir, 'd'.repeat(32), payload);
    await runScenario(tmpDir, 'source-tamper-reject', {
      batchDir: scenD.batchDir,
      expectError: /成品发生变化，请检查本批记录/,
      hooks: {
        onCreateTask: () => {
          const tampered = Buffer.from(scenD.files[1].buf);
          tampered[tampered.length - 1] ^= 0xff;
          fs.writeFileSync(scenD.files[1].imgPath, tampered);
          const later = new Date(Date.now() + 180_000);
          fs.utimesSync(scenD.files[1].imgPath, later, later);
        },
      },
    });

    // Scenario E: real subprocess invocation of upload.cjs (CLI stdin/stdout protocol, keeping stdin open like cloud_export.py)
    const scenE = makeBatchFixture(tmpDir, 'e'.repeat(32), payload, { tamperBeforeRead: true });
    const cli = await new Promise((resolve, reject) => {
      const child = spawn(process.execPath, [UPLOAD_BUNDLE_PATH, scenE.batchDir], {
        stdio: ['pipe', 'pipe', 'pipe'],
      });
      let stdout = '', stderr = '';
      child.stdout.on('data', (d) => (stdout += d));
      child.stderr.on('data', (d) => (stderr += d));
      child.on('error', reject);
      child.on('close', (status) => resolve({ status, stdout, stderr }));
      child.stdin.write(JSON.stringify({ token: 'v15-token', owner: 'mockup-psd', deviceId: 'v15-device' }) + '\n');
    });
    assert.equal(cli.status, 1, 'tampered CLI run must exit 1, got: ' + cli.status + ' stderr=' + cli.stderr);
    const lastLine = cli.stdout.trim().split(/\r?\n/).pop();
    const parsed = JSON.parse(lastLine);
    assert.match(parsed.error, /本批成品已被替换/);

    // Scenario F: fast path invokes fs.lstatSync strictly ONCE per image (no double lstat)
    const scenF = makeBatchFixture(tmpDir, 'f'.repeat(32), payload);
    const origLstatSync = fs.lstatSync;
    let fastLstatCount = 0;
    fs.lstatSync = function (p, opts) {
      if (String(p).startsWith(path.join(scenF.batchDir, 'images'))) fastLstatCount++;
      return origLstatSync.call(fs, p, opts);
    };
    try {
      await runScenario(tmpDir, 'fast-path-single-lstat', { batchDir: scenF.batchDir, expectedRows: 2 });
      assert.equal(fastLstatCount, 2, 'fast path must call lstatSync exactly once per image');
    } finally {
      fs.lstatSync = origLstatSync;
    }

    // Scenario G: mid-hash TOCTOU mutation during read() fallback triggers post-hash lstatSync rejection
    const scenG = makeBatchFixture(tmpDir, '1'.repeat(32), payload, { touchBeforeRead: true });
    const origReadSync = fs.readSync;
    let bumped = false;
    fs.readSync = function (...args) {
      const n = origReadSync.apply(fs, args);
      if (!bumped && n > 0) {
        bumped = true;
        const later = new Date(Date.now() + 240_000);
        fs.utimesSync(scenG.files[0].imgPath, later, later);
      }
      return n;
    };
    try {
      await runScenario(tmpDir, 'read-mid-hash-toctou-reject', {
        batchDir: scenG.batchDir,
        expectError: /本批成品已被替换/,
      });
    } finally {
      fs.readSync = origReadSync;
    }

    console.log('ALL_V15_MOCKUP_WORKER_TESTS_PASSED');
  } finally {
    fs.rmSync(tmpDir, { recursive: true, force: true });
  }
}

main().catch((err) => {
  console.error(err);
  process.exit(1);
});

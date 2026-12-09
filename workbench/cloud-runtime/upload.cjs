"use strict";
var __defProp = Object.defineProperty;
var __getOwnPropDesc = Object.getOwnPropertyDescriptor;
var __getOwnPropNames = Object.getOwnPropertyNames;
var __hasOwnProp = Object.prototype.hasOwnProperty;
var __esm = (fn, res, err) => function __init() {
  if (err) throw err[0];
  try {
    return fn && (res = (0, fn[__getOwnPropNames(fn)[0]])(fn = 0)), res;
  } catch (e) {
    throw err = [e], e;
  }
};
var __commonJS = (cb, mod) => function __require() {
  try {
    return mod || (0, cb[__getOwnPropNames(cb)[0]])((mod = { exports: {} }).exports, mod), mod.exports;
  } catch (e) {
    throw mod = 0, e;
  }
};
var __export = (target, all) => {
  for (var name in all)
    __defProp(target, name, { get: all[name], enumerable: true });
};
var __copyProps = (to, from, except, desc) => {
  if (from && typeof from === "object" || typeof from === "function") {
    for (let key of __getOwnPropNames(from))
      if (!__hasOwnProp.call(to, key) && key !== except)
        __defProp(to, key, { get: () => from[key], enumerable: !(desc = __getOwnPropDesc(from, key)) || desc.enumerable });
  }
  return to;
};
var __toCommonJS = (mod) => __copyProps(__defProp({}, "__esModule", { value: true }), mod);

// D:/云图工作台/electron/upload-policy.mjs
var upload_policy_exports = {};
__export(upload_policy_exports, {
  startUploadClock: () => startUploadClock,
  storageFailure: () => storageFailure,
  transferDeadline: () => transferDeadline,
  uploadFailure: () => uploadFailure
});
function transferDeadline(size, expiresAt, now = Date.now()) {
  const bytes = Math.max(0, Number(size) || 0);
  const duration = Math.min(MAX_TOTAL_MS, 9e4 + Math.ceil(bytes / 262144 * 1e3));
  const expires = typeof expiresAt === "string" ? Date.parse(expiresAt) : NaN;
  return Math.min(now + duration, Number.isFinite(expires) ? expires - CONFIRM_RESERVE_MS : Infinity);
}
function uploadFailure(kind, message, status, retryAfter) {
  const retryable = kind === "network" || kind === "timeout" || kind === "http" && (status === 408 || status === 429 || status >= 500 && status < 600);
  return Object.assign(Error(message), { kind, status, retryAfter, retryable });
}
function storageFailure(status, body = "", retryAfter) {
  const xml = String(body).slice(0, 8192);
  const expired = /<Code>\s*RequestExpired\s*<\/Code>/i.test(xml) || /<Code>\s*AccessDenied\s*<\/Code>/i.test(xml) && /<Message>\s*(?:Request has expired|Request is expired)\b/i.test(xml);
  if (status === 403 && expired) return uploadFailure("signature-expired", "\u4E0A\u4F20\u7B7E\u540D\u5DF2\u8FC7\u671F", status);
  if (status === 401 || status === 403) return uploadFailure("auth", "\u5B58\u50A8\u62D2\u7EDD\u4E0A\u4F20\u6388\u6743\uFF08HTTP " + status + "\uFF09\uFF0C\u8BF7\u68C0\u67E5\u5B58\u50A8\u7B7E\u540D\u6216\u6743\u9650", status);
  const seconds = Number(retryAfter);
  const retryDate = typeof retryAfter === "string" ? Date.parse(retryAfter) : NaN;
  const delay = Number.isFinite(seconds) && seconds > 0 ? seconds : Number.isFinite(retryDate) ? Math.max(1, (retryDate - Date.now()) / 1e3) : void 0;
  return uploadFailure("http", "\u5B58\u50A8\u8FD4\u56DE HTTP " + status, status, delay);
}
function startUploadClock(deadlineAt, onTimeout) {
  let stopped = false, connected = false, idleTimer;
  const fail = (message) => {
    if (stopped) return;
    stop();
    onTimeout(uploadFailure("timeout", message));
  };
  const connectTimer = setTimeout(() => fail("\u8FDE\u63A5\u5B58\u50A8\u8D85\u65F6\uFF0C\u8BF7\u68C0\u67E5\u7F51\u7EDC"), CONNECT_MS);
  const totalTimer = setTimeout(() => fail("\u56FE\u7247\u4E0A\u4F20\u8FBE\u5230\u672C\u6B21\u4F20\u8F93\u65F6\u9650\uFF0C\u8BF7\u91CD\u8BD5"), Math.max(0, deadlineAt - Date.now()));
  function activity() {
    if (stopped) return;
    if (!connected) {
      connected = true;
      clearTimeout(connectTimer);
    }
    clearTimeout(idleTimer);
    idleTimer = setTimeout(() => fail("\u4E0A\u4F20\u957F\u65F6\u95F4\u6CA1\u6709\u4F20\u8F93\u8FDB\u5C55\uFF0C\u8BF7\u68C0\u67E5\u7F51\u7EDC\u6216\u6E90\u6587\u4EF6"), IDLE_MS);
  }
  function stop() {
    stopped = true;
    clearTimeout(connectTimer);
    clearTimeout(idleTimer);
    clearTimeout(totalTimer);
  }
  return { activity, stop };
}
var CONNECT_MS, IDLE_MS, MAX_TOTAL_MS, CONFIRM_RESERVE_MS;
var init_upload_policy = __esm({
  "D:/\u4E91\u56FE\u5DE5\u4F5C\u53F0/electron/upload-policy.mjs"() {
    CONNECT_MS = 15e3;
    IDLE_MS = 35e3;
    MAX_TOTAL_MS = 27e4;
    CONFIRM_RESERVE_MS = 2e4;
  }
});

// D:/云图工作台/src/upload-telemetry.ts
var UploadSpeed;
var init_upload_telemetry = __esm({
  "D:/\u4E91\u56FE\u5DE5\u4F5C\u53F0/src/upload-telemetry.ts"() {
    UploadSpeed = class {
      total = 0;
      samples = [{ time: performance.now(), bytes: 0 }];
      add(bytes) {
        this.total += Math.max(0, bytes);
      }
      sample() {
        const time = performance.now();
        while (this.samples.length > 1 && this.samples[1].time <= time - 5e3) this.samples.shift();
        const first = this.samples[0];
        this.samples.push({ time, bytes: this.total });
        return Math.round((this.total - first.bytes) * 1e3 / Math.max(250, time - first.time));
      }
    };
  }
});

// D:/云图工作台/src/upload-checkpoint.ts
var CHECKPOINT_PAGE_SIZE, UploadCheckpoint;
var init_upload_checkpoint = __esm({
  "D:/\u4E91\u56FE\u5DE5\u4F5C\u53F0/src/upload-checkpoint.ts"() {
    CHECKPOINT_PAGE_SIZE = 100;
    UploadCheckpoint = class {
      layout;
      chain = Promise.resolve();
      restore(items, data) {
        this.layout = void 0;
        if (data?.checkpointKey && typeof data.savedCount === "number" && data.savedCount <= items.length) {
          this.layout = { items, key: data.checkpointKey, saved: data.savedCount, positions: /* @__PURE__ */ new Map(), dirty: /* @__PURE__ */ new Set(), indexed: 0 };
        }
      }
      index(items) {
        if (this.layout?.items !== items) {
          this.layout = { items, key: crypto.randomUUID(), saved: 0, positions: /* @__PURE__ */ new Map(), dirty: /* @__PURE__ */ new Set(), indexed: 0 };
        }
        const layout = this.layout;
        while (layout.indexed < items.length) {
          layout.positions.set(items[layout.indexed], layout.indexed);
          layout.indexed++;
        }
        return layout;
      }
      mark(items, item) {
        if (this.layout?.items !== items) return;
        const position = this.layout.positions.get(item);
        if (position !== void 0) this.layout.dirty.add(position);
      }
      through(items, batch) {
        const { positions } = this.index(items);
        return Math.max(0, ...batch.map((item) => (positions.get(item) ?? -1) + 1));
      }
      needsSeed(items) {
        return (this.layout?.items === items ? this.layout.saved : 0) < items.length;
      }
      write(ownerId, state, mode, save, current) {
        const operation = this.chain.then(async () => {
          if (!current()) return;
          const layout = this.index(state.items);
          const { items } = layout;
          const limit = mode === "all" ? items.length : mode === "one" ? Math.min(items.length, layout.saved + CHECKPOINT_PAGE_SIZE) : mode === "progress" ? layout.saved : Math.min(items.length, mode);
          const meta = {
            ownerId,
            batchMode: state.batchMode,
            transportMode: state.transportMode,
            taskId: state.taskId,
            clientTaskId: state.clientTaskId,
            groupId: state.groupId,
            groupTicket: state.groupTicket
          };
          const expected = items.length + (state.missingCheckpointItems ?? 0);
          const header = JSON.stringify({ expected, meta });
          while (current()) {
            const positions = Array.from(layout.dirty).filter((position) => position < layout.saved).slice(0, CHECKPOINT_PAGE_SIZE);
            for (let i = layout.saved; i < limit && positions.length < CHECKPOINT_PAGE_SIZE; i++) positions.push(i);
            if (!positions.length && layout.header === header) break;
            positions.sort((a, b) => a - b);
            const changes = positions.map((position) => {
              const { previewUrl: _preview, ...item } = items[position];
              return { position, item };
            });
            for (const position of positions) layout.dirty.delete(position);
            try {
              const saved = await save({ key: layout.key, expected, meta, changes });
              if (!Number.isInteger(saved) || saved < layout.saved || saved > items.length || positions.some((position) => position >= saved)) throw Error("\u672C\u5730\u6E05\u5355\u4FDD\u5B58\u56DE\u6267\u4E0D\u5B8C\u6574");
              layout.saved = saved;
              layout.header = header;
            } catch (error) {
              for (const position of positions) layout.dirty.add(position);
              throw error;
            }
            if (mode === "one") break;
          }
        });
        this.chain = operation.catch(() => {
        });
        return operation;
      }
    };
  }
});

// D:/云图工作台/src/upload-packs.ts
function nextPack(items, offset) {
  const first = items[offset];
  const members = [first];
  let size = first.size;
  while (members.length < PACK_FILE_LIMIT && offset + members.length < items.length) {
    const candidate = items[offset + members.length];
    if (first.packKey ? candidate.packKey !== first.packKey : !!candidate.packKey) break;
    if (size + candidate.size > PACK_BYTE_LIMIT) break;
    members.push(candidate);
    size += candidate.size;
  }
  if (first.packKey && members.some((item, index) => item.packPosition !== index || first.id !== first.packKey))
    throw Error("\u672C\u5730\u56FE\u7247\u5305\u6E05\u5355\u4E0D\u5B8C\u6574\uFF0C\u8BF7\u91CD\u65B0\u8BFB\u53D6\u539F\u4EFB\u52A1");
  return members;
}
function packedDemand(items, offset, limit) {
  let lanes = 0;
  while (offset < items.length && lanes < limit) {
    offset += nextPack(items, offset).length;
    lanes++;
  }
  return lanes;
}
var PACK_FILE_LIMIT, PACK_BYTE_LIMIT, PackLookahead;
var init_upload_packs = __esm({
  "D:/\u4E91\u56FE\u5DE5\u4F5C\u53F0/src/upload-packs.ts"() {
    PACK_FILE_LIMIT = 12;
    PACK_BYTE_LIMIT = 24 * 1024 * 1024;
    PackLookahead = class {
      uploads = [];
      preparationMs = [];
      nextSample = 0;
      goal = 2;
      lowSamples = 0;
      recordPut(start, end) {
        this.uploads = this.uploads.filter((put) => put.end > end - 6e3);
        this.uploads.push({ start, end });
      }
      recordPreparation(ms) {
        this.preparationMs.push(ms);
        if (this.preparationMs.length > 24) this.preparationMs.shift();
      }
      target(now) {
        if (now < this.nextSample) return this.goal;
        this.nextSample = now + 2e3;
        const begin = now - 6e3;
        this.uploads = this.uploads.filter((put) => put.end > begin);
        const recent = [...this.uploads].sort((a, b) => a.start - b.start);
        let covered = 0, packs = 0, last = begin;
        for (const put of recent) {
          const left = Math.max(begin, put.start);
          covered += Math.max(0, put.end - Math.max(last, left));
          packs += (put.end - left) / Math.max(1, put.end - put.start);
          last = Math.max(last, put.end);
        }
        if (covered < 400 || !this.preparationMs.length) return this.goal;
        const sorted = [...this.preparationMs].sort((a, b) => a - b);
        const predicted = 1 + packs * sorted[Math.ceil(sorted.length * 0.75) - 1] / covered;
        const desired = Math.max(2, Math.min(8, Math.ceil(predicted)));
        if (desired > this.goal) {
          this.goal = Math.min(desired, this.goal + 2);
          this.lowSamples = 0;
        } else if (desired < this.goal && predicted < Math.max(1.9, (this.goal - 1) * 0.8)) {
          if (++this.lowSamples >= 2) {
            this.goal--;
            this.lowSamples = 0;
          }
        } else this.lowSamples = 0;
        return this.goal;
      }
    };
  }
});

// D:/云图工作台/src/upload.ts
var upload_exports = {};
__export(upload_exports, {
  UploadEngine: () => UploadEngine,
  retryOperation: () => retryOperation,
  runLimited: () => runLimited,
  wait: () => wait
});
function aborted(signal) {
  if (signal.aborted) throw new DOMException("\u5DF2\u6682\u505C", "AbortError");
}
async function bounded(operation, signal, ms, message) {
  let timer;
  let stop;
  const limit = new Promise((_resolve, reject) => {
    timer = setTimeout(() => reject(Error(message)), ms);
    if (signal) {
      stop = () => reject(new DOMException("\u5DF2\u6682\u505C", "AbortError"));
      if (signal.aborted) stop();
      else signal.addEventListener("abort", stop, { once: true });
    }
  });
  try {
    if (signal) aborted(signal);
    return await Promise.race([Promise.resolve().then(() => {
      if (signal) aborted(signal);
      return operation();
    }), limit]);
  } finally {
    clearTimeout(timer);
    if (stop) signal?.removeEventListener("abort", stop);
  }
}
function wait(ms, signal) {
  return new Promise((resolve, reject) => {
    aborted(signal);
    const stop = () => {
      clearTimeout(timer);
      reject(new DOMException("\u5DF2\u6682\u505C", "AbortError"));
    };
    const timer = setTimeout(() => {
      signal.removeEventListener("abort", stop);
      resolve();
    }, ms);
    signal.addEventListener("abort", stop, { once: true });
  });
}
function isRetryable(error) {
  const value = error;
  const status = Number(value?.status);
  return value?.retryable !== false && value?.name !== "AbortError" && (!(status >= 400 && status < 500) || status === 408 || status === 429);
}
function retryDelay(error, attempt, base = 750) {
  const retryAfter = Number(error?.retryAfter);
  return error?.status === 429 || error?.status === 503 && retryAfter > 0 ? Math.min(3e4, Math.max(1e3, (retryAfter || 2) * 1e3)) : base * 2 ** attempt;
}
function expiredSignature(error) {
  return error?.kind === "signature-expired";
}
async function retryOperation(operation, retries, signal, delay = 750) {
  for (let attempt = 0; ; attempt++) {
    aborted(signal);
    try {
      return await operation();
    } catch (error) {
      aborted(signal);
      if (attempt >= retries || !isRetryable(error)) throw error;
      await wait(retryDelay(error, attempt, delay), signal);
    }
  }
}
async function runLimited(items, operation, signal, limit = 5) {
  let cursor = 0;
  await Promise.all(Array.from({ length: Math.min(limit, items.length) }, async () => {
    while (!signal.aborted && cursor < items.length) {
      const item = items[cursor++];
      await operation(item);
    }
  }));
}
var MAX_UPLOAD_SLOTS, membersOf, UploadEngine;
var init_upload = __esm({
  "D:/\u4E91\u56FE\u5DE5\u4F5C\u53F0/src/upload.ts"() {
    init_upload_policy();
    init_upload_telemetry();
    init_upload_checkpoint();
    init_upload_packs();
    MAX_UPLOAD_SLOTS = 20;
    membersOf = (entry) => entry.members ?? [entry.item];
    UploadEngine = class {
      constructor(callback, config2 = {}) {
        this.callback = callback;
        this.config = config2;
        if (typeof window !== "undefined" && window.desktop) {
          window.desktop.onUploadProgress(({ fileId, loaded, total }) => {
            if (this.packProgress(fileId, loaded)) return;
            const item = this.speed ? this.nativeTransfers.get(fileId) : this.state.items.find((i) => i.nativeId === fileId);
            if (item && item.status === "uploading") this.progress(item, loaded, total);
          });
          this.restoreReady = bounded(() => window.desktop.loadManifest(), void 0, 8e3, "\u672C\u5730\u4EFB\u52A1\u8BFB\u53D6\u8D85\u65F6\uFF0C\u8BF7\u68C0\u67E5\u78C1\u76D8\u72B6\u6001").then((data) => {
            this.restored = data;
            if (data?.recoveryWarning) this.state.persistenceError = data.recoveryWarning;
          }).catch((e) => {
            this.restored = null;
            this.state.persistenceError = String(e);
            this.emit(false, true);
          });
          window.desktop.onPrepareClose?.(async () => {
            await this.pause();
            await this.flushManifest();
          });
        }
      }
      callback;
      config;
      state = { items: [], status: "idle" };
      producer;
      async streamMockup(groupId, batchId, name, expected, read) {
        if (this.running || !this.ownerId || !Number.isSafeInteger(expected) || expected < 1) throw Error("\u4E91\u56FE\u5957\u56FE\u4EFB\u52A1\u65E0\u6548");
        if (this.state.clientTaskId && this.state.clientTaskId !== batchId) throw Error("\u4E91\u56FE\u6279\u6B21\u8EAB\u4EFD\u4E0D\u4E00\u81F4");
        if (this.state.groupId && this.state.groupId !== groupId) throw Error("\u672C\u6279\u4E1A\u52A1\u8D26\u53F7\u5DF2\u53D8\u5316");
        this.state.clientTaskId = batchId;
        this.state.transportMode = "packed-v1";
        this.state.batchMode = "chunked-v1";
        this.producer = { name, expected, read };
        try {
          const initial = read();
          this.state.items.push(...initial.items);
          if (!this.state.items.length) throw Error("\u5C1A\u65E0\u5DF2\u5B8C\u6210\u7684\u5957\u56FE");
          await this.runGroup(groupId);
          if (this.state.status !== "completed" || this.state.items.length !== expected || this.state.items.some((i) => i.status !== "success" || !i.url))
            throw Error(this.state.error || this.state.items.find((i) => i.error)?.error || "\u4E91\u56FE\u4EA4\u4ED8\u5C1A\u672A\u5B8C\u6210");
        } finally {
          this.producer = void 0;
        }
      }
      ownerEpoch = 0;
      ownerId = "";
      restored;
      restoreReady = Promise.resolve();
      files = /* @__PURE__ */ new Map();
      controller;
      running = false;
      options = { retries: 3, scanSubfolders: true, checkDuplicates: true, notify: true, batchUpload: false };
      apiBase = "";
      deviceId = "";
      generation = 0;
      speed;
      packedUpload = false;
      legacyItems;
      packTransfers = /* @__PURE__ */ new Map();
      checkpoint = new UploadCheckpoint();
      jobs = [];
      legacyAhead = false;
      flow;
      stopFlow = false;
      freshGroup = false;
      checkpointFailure;
      transfers = /* @__PURE__ */ new Map();
      nativeTransfers = /* @__PURE__ */ new Map();
      selectionEpoch = 0;
      uiTimer;
      persistTimer;
      persistDirty = false;
      saveInFlight;
      drain;
      resolveDrain;
      async bindUser(userId) {
        const binding = ++this.ownerEpoch;
        await this.restoreReady;
        if (binding !== this.ownerEpoch || this.ownerId === userId) return;
        this.selectionEpoch++;
        await this.pause();
        if (binding !== this.ownerEpoch) return;
        const desktop = typeof window !== "undefined" ? window.desktop : void 0;
        if (desktop?.loadUserManifest) {
          try {
            if (this.ownerId) await this.flushManifest();
            if (binding !== this.ownerEpoch) return;
            if (userId) {
              const checkpoint = await bounded(() => desktop.loadUserManifest(userId), void 0, 8e3, "\u672C\u5730\u4EFB\u52A1\u8BFB\u53D6\u8D85\u65F6\uFF0C\u8BF7\u68C0\u67E5\u78C1\u76D8\u72B6\u6001");
              if (binding !== this.ownerEpoch) return;
              this.restored = checkpoint;
            } else this.restored = void 0;
          } catch (error) {
            if (binding !== this.ownerEpoch) return;
            this.state.persistenceError = "\u672C\u5730\u4EFB\u52A1\u5207\u6362\u5931\u8D25\uFF1A" + String(error);
            this.emit(false, true);
            throw error;
          }
        } else if (userId && this.restored === void 0 && desktop) {
          try {
            const checkpoint = await bounded(() => window.desktop.loadManifest(), void 0, 8e3, "\u672C\u5730\u4EFB\u52A1\u8BFB\u53D6\u8D85\u65F6\uFF0C\u8BF7\u68C0\u67E5\u78C1\u76D8\u72B6\u6001");
            if (binding !== this.ownerEpoch) return;
            this.restored = checkpoint;
          } catch (error) {
            if (binding !== this.ownerEpoch) return;
            this.restored = null;
            this.state.persistenceError = String(error);
          }
        }
        this.generation++;
        clearTimeout(this.uiTimer);
        for (const i of this.state.items) if (i.previewUrl) URL.revokeObjectURL(i.previewUrl);
        this.files.clear();
        const warning = this.state.persistenceError;
        this.ownerId = userId;
        if (userId && this.restored?.ownerId === userId) {
          const data = this.restored;
          this.state = { ...data, status: "paused", items: (data.items || []).map((i) => ({ ...i, status: i.status === "success" ? "success" : "pending" })), persistenceError: data.recoveryWarning || warning };
        } else this.state = { items: [], status: "idle", persistenceError: warning };
        const loaded = this.restored?.ownerId === userId ? this.restored : void 0;
        if (loaded?.expectedCount > this.state.items.length)
          this.state.missingCheckpointItems = loaded.expectedCount - this.state.items.length;
        this.legacyItems = loaded?.items?.length && !loaded.transportMode ? this.state.items : void 0;
        this.checkpoint.restore(this.state.items, loaded);
        this.checkpointFailure = void 0;
        this.restored = void 0;
        const jobs = userId && desktop?.listWork ? await desktop.listWork(userId) : [];
        if (binding !== this.ownerEpoch) return;
        this.jobs = jobs;
        const head = this.jobs[0];
        this.legacyAhead = !!head && !this.state.groupTicket && this.state.items.some((item) => item.status !== "success");
        if (!this.legacyAhead && (this.state.groupTicket || head)) {
          if (!this.state.groupTicket || this.state.groupTicket !== head?.ticket) this.resetGroup();
          else if (this.state.missingCheckpointItems && desktop?.openWorkGroup) {
            const page = await desktop.openWorkGroup(userId);
            if (binding !== this.ownerEpoch) return;
            this.installGroup(page.files, !!page.recovered);
          }
        }
        const migrated = this.splitFinishedBatch();
        this.emit(migrated, true);
      }
      emit(persist = true, immediate) {
        this.state.worklist = this.jobs;
        this.state.legacyAhead = this.legacyAhead;
        const large = this.state.items.length >= 1e3;
        const publish = () => {
          this.uiTimer = void 0;
          this.callback({ ...this.state, items: this.state.items.map((item) => ({ ...item })) });
        };
        if (!this.config.onMockupConfirmed) {
          if (immediate ?? (persist && !large)) {
            clearTimeout(this.uiTimer);
            publish();
          } else if (!this.uiTimer) this.uiTimer = setTimeout(publish, large ? 250 : 100);
        }
        if (persist && typeof window !== "undefined" && window.desktop) {
          this.persistDirty = true;
          if (window.desktop.saveManifestPatch) this.scheduleCheckpoint(this.checkpoint.needsSeed(this.state.items) ? 0 : large ? 1e3 : 250);
          else if (!this.persistTimer) this.persistTimer = setTimeout(() => {
            this.persistTimer = void 0;
            void this.flushManifest().catch(() => {
            });
          }, large ? 1e3 : 250);
        }
      }
      scheduleCheckpoint(delay) {
        if (!this.ownerId || this.persistTimer || this.checkpointFailure) return;
        this.persistTimer = setTimeout(async () => {
          this.persistTimer = void 0;
          try {
            await this.writeCheckpoint("one");
            if (this.checkpoint.needsSeed(this.state.items)) this.scheduleCheckpoint(0);
          } catch {
          }
        }, delay);
      }
      async writeCheckpoint(mode) {
        const desktop = window.desktop;
        if (!desktop?.saveManifestPatch || !this.ownerId) return;
        const state = this.state, owner = this.ownerId;
        try {
          await this.checkpoint.write(
            owner,
            state,
            mode,
            (data) => bounded(() => desktop.saveManifestPatch(data), void 0, 8e3, "\u672C\u5730\u6E05\u5355\u5199\u5165\u8D85\u65F6"),
            () => this.state === state && this.ownerId === owner
          );
          if (this.state === state && !this.checkpointFailure && state.persistenceError) {
            state.persistenceError = void 0;
            this.emit(false, true);
          }
        } catch (error) {
          if (this.state === state) {
            this.checkpointFailure = error;
            state.persistenceError = "\u672C\u5730\u4EFB\u52A1\u4FDD\u5B58\u5931\u8D25\uFF1A" + String(error);
            this.emit(false, true);
          }
          throw error;
        }
      }
      markCheckpoint(item) {
        this.checkpoint.mark(this.state.items, item);
      }
      async saveThrough(batch) {
        if (window.desktop?.saveManifestPatch) {
          if (this.checkpointFailure) throw this.checkpointFailure;
          await this.writeCheckpoint(this.checkpoint.through(this.state.items, batch));
        } else await this.flushManifest();
      }
      async flushManifest() {
        const desktop = typeof window !== "undefined" ? window.desktop : void 0;
        if (!desktop) return;
        clearTimeout(this.persistTimer);
        this.persistTimer = void 0;
        if (desktop.saveManifestPatch) {
          await this.writeCheckpoint("all");
          this.checkpointFailure = void 0;
          this.state.persistenceError = void 0;
          if (desktop.flushManifest) await bounded(() => desktop.flushManifest(), void 0, 8e3, "\u672C\u5730\u4EFB\u52A1\u4FDD\u5B58\u8D85\u65F6\uFF0C\u8BF7\u68C0\u67E5\u78C1\u76D8\u72B6\u6001");
          return;
        }
        if (!this.ownerId) {
          this.persistDirty = false;
          if (this.saveInFlight) await this.saveInFlight;
          if (desktop.flushManifest) await bounded(() => desktop.flushManifest(), void 0, 8e3, "\u672C\u5730\u4EFB\u52A1\u4FDD\u5B58\u8D85\u65F6\uFF0C\u8BF7\u68C0\u67E5\u78C1\u76D8\u72B6\u6001");
          return;
        }
        this.persistDirty = true;
        if (this.saveInFlight) return this.saveInFlight;
        this.saveInFlight = (async () => {
          do {
            while (this.persistDirty) {
              this.persistDirty = false;
              const { telemetry: _live, ...checkpoint } = this.state;
              const snapshot = { ...checkpoint, ownerId: this.ownerId, items: this.state.items.map(({ previewUrl, ...item }) => ({ ...item })) };
              await bounded(() => desktop.saveManifest(snapshot), void 0, 8e3, "\u672C\u5730\u4EFB\u52A1\u4FDD\u5B58\u8D85\u65F6\uFF0C\u8BF7\u68C0\u67E5\u78C1\u76D8\u72B6\u6001");
            }
            this.state.persistenceError = void 0;
            if (desktop.flushManifest) await bounded(() => desktop.flushManifest(), void 0, 8e3, "\u672C\u5730\u4EFB\u52A1\u4FDD\u5B58\u8D85\u65F6\uFF0C\u8BF7\u68C0\u67E5\u78C1\u76D8\u72B6\u6001");
          } while (this.persistDirty);
        })().catch((e) => {
          this.state.persistenceError = "\u672C\u5730\u4EFB\u52A1\u4FDD\u5B58\u5931\u8D25\uFF1A" + String(e);
          this.emit(false, true);
          throw e;
        }).finally(() => {
          this.saveInFlight = void 0;
        });
        return this.saveInFlight;
      }
      setOptions(options) {
        if (options.packedUpload !== void 0) this.packedUpload = options.packedUpload;
        this.options = { ...this.options, ...options, retries: Math.max(0, Math.min(3, options.retries ?? this.options.retries)) };
      }
      selectTransport() {
        const canPack = this.options.batchUpload && this.packedUpload && !!window.desktop?.preparePack && !!window.desktop?.releasePack;
        if (!this.state.taskId && !this.state.clientTaskId && this.state.items !== this.legacyItems)
          this.state.transportMode = canPack && this.state.items.every((item) => item.nativeId && !item.compressed) ? "packed-v1" : void 0;
        return canPack;
      }
      async init() {
        if (this.apiBase) return;
        const desktop = typeof window !== "undefined" ? window.desktop : void 0;
        const native = desktop ? await desktop.getConfig() : void 0;
        const valid = (value) => typeof value === "string" && !!value.trim() && value.length <= 120 && !/[\u0000-\u001f]/.test(value);
        if (desktop && !valid(this.config.deviceId ?? native?.deviceId)) throw Object.assign(Error("\u672C\u673A\u8BBE\u5907\u6807\u8BC6\u5F02\u5E38\uFF0C\u8BF7\u5B8C\u5168\u9000\u51FA\u8F6F\u4EF6\u540E\u91CD\u65B0\u6253\u5F00\uFF1B\u4ECD\u5931\u8D25\u8BF7\u66F4\u65B0\u8F6F\u4EF6"), { retryable: false });
        const base = this.config.apiBase || native?.apiBase || location.origin;
        const parsed = new URL(base);
        if (desktop && (parsed.protocol !== "https:" || parsed.username || parsed.password)) throw Object.assign(Error("\u672C\u673A\u670D\u52A1\u5730\u5740\u5F02\u5E38\uFF0C\u8BF7\u66F4\u65B0\u8F6F\u4EF6"), { retryable: false });
        let device = this.config.deviceId || native?.deviceId;
        if (!desktop && !valid(device)) {
          device = localStorage.getItem("yuntu-device");
          if (!valid(device)) {
            device = crypto.randomUUID();
            localStorage.setItem("yuntu-device", device);
          }
        }
        this.apiBase = base.replace(/\/$/, "");
        this.deviceId = device;
      }
      async api(path2, body, signal, method = body === void 0 ? "GET" : "POST") {
        const controller = new AbortController();
        let timer;
        const token = this.config.getToken?.() ?? sessionStorage.getItem("yuntu-token");
        const stop = () => controller.abort(signal?.reason);
        if (signal?.aborted) stop();
        else signal?.addEventListener("abort", stop, { once: true });
        const deadline = new Promise((_resolve, reject) => {
          timer = setTimeout(() => {
            reject(Error("\u4E0A\u4F20\u670D\u52A1\u8FDE\u63A5\u8D85\u65F6\uFF0C\u8BF7\u7A0D\u540E\u91CD\u8BD5"));
            controller.abort();
          }, /\/(fail|release)$/.test(path2) || path2 === "/uploads/activity" && body?.active === false ? 3e3 : 15e3);
        });
        const cancelled = new Promise((_resolve, reject) => {
          if (controller.signal.aborted) reject(new DOMException("\u5DF2\u6682\u505C", "AbortError"));
          else controller.signal.addEventListener("abort", () => reject(new DOMException("\u5DF2\u6682\u505C", "AbortError")), { once: true });
        });
        const request = async () => {
          await this.init();
          aborted(controller.signal);
          const res = await fetch(this.apiBase + "/api" + path2, { method, headers: { "Content-Type": "application/json", "Authorization": "Bearer " + (token || ""), "X-Device-Id": this.deviceId }, body: body === void 0 ? void 0 : JSON.stringify(body), signal: controller.signal });
          const data = await res.json().catch(() => ({}));
          if (!res.ok) throw Object.assign(Error(data.error || "\u8BF7\u6C42\u5931\u8D25 " + res.status), { status: res.status, retryAfter: Number(res.headers.get("Retry-After") || 2) });
          return data;
        };
        try {
          return await Promise.race([request(), deadline, cancelled]);
        } finally {
          clearTimeout(timer);
          signal?.removeEventListener("abort", stop);
        }
      }
      control(path2, body, signal) {
        return retryOperation(() => this.api(path2, body, signal), this.options.retries, signal);
      }
      newBatch(items = []) {
        const keep = new Set(items.map((item) => item.id));
        for (const item of this.state.items) if (!keep.has(item.id)) {
          if (item.previewUrl) URL.revokeObjectURL(item.previewUrl);
          this.files.delete(item.id);
        }
        this.state = { items, status: "ready", persistenceError: this.state.persistenceError };
      }
      splitFinishedBatch() {
        if (this.state.missingCheckpointItems || this.state.batchMode === "chunked-v1") return false;
        const registered = this.state.items.filter((item) => item.fileId), fresh = this.state.items.filter((item) => !item.fileId);
        if (this.state.taskId && registered.length && fresh.length && registered.every((item) => item.status === "success")) {
          const legacy = this.state.items === this.legacyItems;
          this.newBatch(fresh);
          if (legacy) this.legacyItems = fresh;
          return true;
        }
        return false;
      }
      addNative(files) {
        if (!files.length) return;
        const missing = this.state.missingCheckpointItems ?? 0;
        if (!missing && this.state.items.length && this.state.items.every((item) => item.status === "success")) this.newBatch();
        const previousCount = this.state.items.length;
        const seen = this.options.checkDuplicates || missing ? new Set(this.state.items.map((item) => JSON.stringify([item.relativePath, item.size]))) : void 0;
        for (const file of files) {
          const key = JSON.stringify([file.relativePath, file.size]);
          if (seen?.has(key)) continue;
          seen?.add(key);
          this.state.items.push({ ...file, id: crypto.randomUUID(), nativeId: file.id, status: "pending", progress: 0 });
        }
        if (missing) this.state.missingCheckpointItems = Math.max(0, missing - (this.state.items.length - previousCount));
        this.selectTransport();
        this.state.status = "ready";
        this.emit();
      }
      async addDesktopFolder() {
        if (this.running) return;
        const epoch = this.selectionEpoch, previous = this.state.status;
        this.state.status = "scanning";
        this.emit(false);
        try {
          const files = await window.desktop.chooseFolder(this.options.scanSubfolders);
          if (epoch === this.selectionEpoch) {
            if (files.length) this.addNative(files);
            else {
              this.state.status = previous;
              this.emit(false, true);
            }
          }
        } catch (e) {
          if (epoch === this.selectionEpoch) {
            this.state.status = "error";
            this.state.error = String(e);
            this.emit();
          }
        }
      }
      async addDesktopFiles() {
        if (this.running) return;
        const epoch = this.selectionEpoch;
        const files = await window.desktop.chooseFiles();
        if (epoch === this.selectionEpoch) this.addNative(files);
      }
      async addDesktopDropped(files) {
        if (this.running) return;
        const epoch = this.selectionEpoch;
        const selected = await window.desktop.resolveDropped(files, this.options.scanSubfolders);
        if (epoch === this.selectionEpoch) this.addNative(selected);
      }
      addBrowserFiles(files) {
        if (this.running) return;
        files = files.filter((file) => /\.(jpe?g|png|webp)$/i.test(file.name) && file.size > 0 && file.size <= 50 * 1024 * 1024 && (this.options.scanSubfolders || (file.webkitRelativePath || file.name).split("/").length <= 2));
        if (!files.length) return;
        if (this.state.items.length && this.state.items.every((item) => item.status === "success")) this.newBatch();
        const seen = this.options.checkDuplicates ? new Set(this.state.items.map((item) => JSON.stringify([item.relativePath, item.size]))) : void 0;
        for (const file of files) {
          if (!/\.(jpe?g|png|webp)$/i.test(file.name) || file.size < 1 || file.size > 50 * 1024 * 1024) continue;
          const relativePath = file.webkitRelativePath || file.name;
          if (!this.options.scanSubfolders && relativePath.split("/").length > 2) continue;
          const key = JSON.stringify([relativePath, file.size]);
          if (seen?.has(key)) continue;
          seen?.add(key);
          const id = crypto.randomUUID();
          this.files.set(id, file);
          this.state.items.push({ id, name: file.name, relativePath, size: file.size, contentType: file.type || (/\.png$/i.test(file.name) ? "image/png" : /\.webp$/i.test(file.name) ? "image/webp" : "image/jpeg"), status: "pending", progress: 0, previewUrl: URL.createObjectURL(file) });
        }
        this.state.status = "ready";
        this.emit();
      }
      async hash(item, signal) {
        if (item.sha256) return item.sha256;
        const desktop = window.desktop;
        if (item.nativeId && desktop) {
          const id = item.nativeId;
          let stopped;
          const stop = () => stopped ??= (desktop.abortHash?.(id) ?? desktop.abortUpload(id)).catch(() => {
          });
          signal.addEventListener("abort", stop, { once: true });
          try {
            return await bounded(() => desktop.hashFile(id), signal, 6e4, "\u56FE\u7247\u8BFB\u53D6\u8D85\u65F6\uFF0C\u8BF7\u68C0\u67E5\u6E90\u6587\u4EF6");
          } catch (error) {
            void stop();
            throw error;
          } finally {
            signal.removeEventListener("abort", stop);
          }
        }
        const file = this.files.get(item.id);
        if (!file) throw Error("\u8BF7\u91CD\u65B0\u9009\u62E9\u6E90\u6587\u4EF6");
        return bounded(async () => {
          const bytes = await crypto.subtle.digest("SHA-256", await file.arrayBuffer());
          return [...new Uint8Array(bytes)].map((n) => n.toString(16).padStart(2, "0")).join("");
        }, signal, 6e4, "\u56FE\u7247\u8BFB\u53D6\u8D85\u65F6\uFF0C\u8BF7\u68C0\u67E5\u6E90\u6587\u4EF6");
      }
      applyRemote(item, file) {
        if (this.producer && (file.clientId !== item.id || file.taskId !== this.state.taskId || file.groupId !== this.state.groupId || file.sha256 !== item.sha256 || file.size !== item.size || file.relativePath !== item.relativePath || item.fileId !== file.id)) throw Error("\u4E91\u56FE\u56DE\u6267\u4E0E\u672C\u6279\u5957\u56FE\u6587\u4EF6\u4E0D\u4E00\u81F4");
        item.blocked = false;
        if (file.status === "success" && typeof file.url === "string" && (file.url.startsWith("https://") || file.url.startsWith("http://"))) {
          if (item.status !== "success" || item.url !== file.url) this.markCheckpoint(item);
          this.config.onMockupConfirmed?.(item.id);
          item.status = "success";
          item.progress = 100;
          item.url = file.url;
          item.error = void 0;
          return true;
        }
        if (file.status === "deleted" || file.status === "expired") {
          this.markCheckpoint(item);
          item.status = "failed";
          item.progress = 0;
          item.url = void 0;
          item.blocked = true;
          item.error = file.status === "deleted" ? "\u670D\u52A1\u5668\u6587\u4EF6\u5DF2\u5220\u9664\uFF0C\u8BF7\u6E05\u7A7A\u961F\u5217\u540E\u91CD\u65B0\u9009\u62E9\u56FE\u7247" : "\u670D\u52A1\u5668\u6587\u4EF6\u5DF2\u8FC7\u671F\uFF0C\u8BF7\u6E05\u7A7A\u961F\u5217\u540E\u91CD\u65B0\u9009\u62E9\u56FE\u7247";
        }
        return false;
      }
      async reconcile(signal) {
        const byId = /* @__PURE__ */ new Map(), byClientId = /* @__PURE__ */ new Map(), seenCursors = /* @__PURE__ */ new Set();
        let cursor;
        const wantedIds = new Set(this.state.items.map((i) => i.fileId)), wantedClients = new Set(this.state.items.map((i) => i.id));
        do {
          const query = new URLSearchParams({ limit: "500" });
          if (cursor) query.set("cursor", cursor);
          const data = await this.control("/tasks/" + this.state.taskId + "?" + query.toString(), void 0, signal);
          aborted(signal);
          if (!Array.isArray(data.files)) throw Error("\u4EFB\u52A1\u6587\u4EF6\u6E05\u5355\u54CD\u5E94\u5F02\u5E38\uFF0C\u8BF7\u7A0D\u540E\u91CD\u8BD5");
          for (const file of data.files) {
            if (wantedIds.has(file.id)) byId.set(file.id, file);
            if (wantedClients.has(file.clientId)) byClientId.set(file.clientId, file);
          }
          const next = data.nextCursor;
          if (next !== void 0 && next !== null && typeof next !== "string") throw Error("\u4EFB\u52A1\u5206\u9875\u54CD\u5E94\u5F02\u5E38\uFF0C\u8BF7\u7A0D\u540E\u91CD\u8BD5");
          if (next && seenCursors.has(next)) throw Error("\u4EFB\u52A1\u5206\u9875\u6E38\u6807\u91CD\u590D\uFF0C\u8BF7\u7A0D\u540E\u91CD\u8BD5");
          if (next) seenCursors.add(next);
          cursor = next || void 0;
        } while (cursor);
        const dissolved = /* @__PURE__ */ new Set();
        for (const item of this.state.items) {
          const file = (item.fileId ? byId.get(item.fileId) : void 0) || byClientId.get(item.id);
          if (file) {
            if (item.fileId !== file.id) this.markCheckpoint(item);
            item.fileId = file.id;
            if (this.applyRemote(item, file)) item.awaitingConfirmation = void 0;
            else if (file.awaitingConfirmation === true) {
              item.awaitingConfirmation = true;
              this.markCheckpoint(item);
            }
            if (item.packKey && !file.packLeaderId && (file.status === "deleted" || file.status === "expired"))
              dissolved.add(item.packKey);
          } else if (item.fileId) {
            this.markCheckpoint(item);
            item.status = "failed";
            item.blocked = true;
            item.error = "\u670D\u52A1\u5668\u6587\u4EF6\u8BB0\u5F55\u4E0D\u5B58\u5728\uFF0C\u8BF7\u6E05\u7A7A\u961F\u5217\u540E\u91CD\u65B0\u9009\u62E9\u56FE\u7247";
          }
        }
        for (const item of this.state.items) if (item.packKey && dissolved.has(item.packKey)) {
          item.packKey = void 0;
          item.packPosition = void 0;
          item.packLeaseId = void 0;
          item.packRunId = void 0;
          item.awaitingConfirmation = void 0;
          this.markCheckpoint(item);
        }
        this.emit();
      }
      async recoverCompleted(item, signal) {
        const data = await this.control("/files/" + item.fileId, void 0, signal);
        aborted(signal);
        if (data.file && this.applyRemote(item, data.file)) {
          this.emit(true, false);
          return true;
        }
        return false;
      }
      async replayPackReceipts(signal) {
        const runs = /* @__PURE__ */ new Map();
        const packed = new Set(this.state.items.filter((item) => item.packPosition === 1).map((item) => item.packKey));
        for (const item of this.state.items) {
          if (item.status === "success" || item.blocked || !item.packRunId || !item.packLeaseId) continue;
          if (packed.has(item.packKey)) {
            item.awaitingConfirmation = true;
            continue;
          }
          if (!runs.has(item.packRunId)) runs.set(item.packRunId, []);
          runs.get(item.packRunId).push(item);
        }
        for (const [runId, items] of runs) {
          for (let offset = 0; offset < items.length; offset += MAX_UPLOAD_SLOTS) {
            const batch = items.slice(offset, offset + MAX_UPLOAD_SLOTS);
            try {
              await this.control("/tasks/" + this.state.taskId + "/upload-leases", {
                runId,
                packed: true,
                demand: 0,
                fileIds: [],
                uploaded: batch.map((item) => ({ fileId: item.fileId, leaseId: item.packLeaseId }))
              }, signal);
            } catch (error) {
              if (error.status !== 409) throw error;
            }
            for (const item of batch) {
              item.awaitingConfirmation = true;
              this.markCheckpoint(item);
            }
          }
          await this.control("/uploads/activity", { active: false, runId }, signal);
        }
      }
      async confirmRecovered(items, signal) {
        const waiting = items.filter((item) => item.awaitingConfirmation && item.fileId && item.status !== "success" && !item.blocked);
        const byFileId = new Map(items.map((item) => [item.fileId, item]));
        const packs = new Set(items.filter((item) => item.packPosition === 1).map((item) => item.packKey));
        for (let i = 0; i < waiting.length; i += 40) {
          const batch = waiting.slice(i, i + 40);
          const packedReceipts = batch.filter((item) => packs.has(item.packKey) && item.packLeaseId && item.packRunId).map((item) => ({ fileId: item.fileId, leaseId: item.packLeaseId, runId: item.packRunId }));
          const result = await this.control("/tasks/" + this.state.taskId + "/confirm-uploads", {
            fileIds: batch.map((item) => item.fileId),
            ...packedReceipts.length ? { packedReceipts } : {}
          }, signal);
          const confirmed = new Map(result.files.map((file) => [file.id, file]));
          for (const file of result.files) {
            const member = byFileId.get(file.id);
            if (member) this.applyRemote(member, file);
          }
          for (const item of batch) {
            const file = confirmed.get(item.fileId);
            if (file) this.applyRemote(item, file);
            else {
              if (packedReceipts.some((r) => r.fileId === item.fileId) && !result.retry?.includes(item.fileId))
                throw Error("\u670D\u52A1\u5668\u672A\u8FD4\u56DE\u56FE\u7247\u5305\u6062\u590D\u7ED3\u679C\uFF0C\u8BF7\u7EE7\u7EED\u4EFB\u52A1\u6062\u590D");
              item.status = "pending";
              item.progress = 0;
            }
            item.awaitingConfirmation = void 0;
            item.packRunId = void 0;
            item.packLeaseId = void 0;
            this.markCheckpoint(item);
          }
        }
      }
      async uploadItem(item, signal, runId) {
        let signatureRefreshed = false;
        try {
          await retryOperation(async () => {
            for (; ; ) {
              let lease;
              let confirming = false;
              try {
                for (; ; ) {
                  aborted(signal);
                  try {
                    lease = await this.api("/files/" + item.fileId + "/lease", runId ? { runId } : {}, signal);
                    break;
                  } catch (error) {
                    if (error.status !== 429) throw error;
                    await wait(retryDelay(error, 0), signal);
                  }
                }
                aborted(signal);
                item.status = "uploading";
                item.progress = 0;
                this.emit(false);
                await this.put(item, lease, signal);
                aborted(signal);
                confirming = true;
                const done = await this.api("/files/" + item.fileId + "/complete", { leaseId: lease.leaseId }, signal);
                if (!done.file || !this.applyRemote(item, done.file))
                  throw Object.assign(Error(item.error || "\u670D\u52A1\u5668\u5C1A\u672A\u786E\u8BA4\u56FE\u7247\u4E0A\u4F20\u6210\u529F\uFF0C\u8BF7\u91CD\u8BD5"), { retryable: false });
                this.emit(true, false);
                return;
              } catch (error) {
                if (confirming && !signal.aborted) {
                  try {
                    if (await this.recoverCompleted(item, signal)) return;
                  } catch {
                  }
                }
                const refresh = !signal.aborted && expiredSignature(error) && !signatureRefreshed;
                if (lease) await this.api("/files/" + item.fileId + (signal.aborted || refresh ? "/release" : "/fail"), {
                  leaseId: lease.leaseId,
                  error: String(error)
                }).catch(() => {
                });
                if (refresh) {
                  signatureRefreshed = true;
                  continue;
                }
                throw error;
              }
            }
          }, this.options.retries, signal);
        } catch (error) {
          if (signal.aborted) {
            item.status = "pending";
            item.progress = 0;
          } else {
            item.status = "failed";
            item.error = String(error);
          }
          this.emit(true, false);
        } finally {
          this.markCheckpoint(item);
        }
      }
      async put(item, lease, signal) {
        aborted(signal);
        const deadlineAt = transferDeadline(item.size, lease.expiresAt);
        if (deadlineAt <= Date.now()) throw uploadFailure("signature-expired", "\u4E0A\u4F20\u7B7E\u540D\u5DF2\u8FC7\u671F");
        const desktop = window.desktop;
        if (item.nativeId && desktop) {
          const id = item.nativeId;
          let stopped;
          const stop = () => stopped ??= desktop.abortUpload(id).catch(() => {
          });
          signal.addEventListener("abort", stop, { once: true });
          try {
            const result = await bounded(
              () => desktop.upload({ fileId: id, url: lease.uploadUrl, headers: lease.headers || {}, deadlineAt }),
              signal,
              deadlineAt - Date.now(),
              "\u56FE\u7247\u4E0A\u4F20\u8FBE\u5230\u672C\u6B21\u4F20\u8F93\u65F6\u9650\uFF0C\u8BF7\u91CD\u8BD5"
            );
            aborted(signal);
            if (typeof result === "object" && result?.ok === false) {
              const { kind, message, status, retryAfter } = result.error;
              throw uploadFailure(kind, message, status, retryAfter);
            }
          } catch (error) {
            await bounded(stop, void 0, 3e3, "\u505C\u6B62\u4E0A\u4F20\u8D85\u65F6").catch(() => {
            });
            const legacyStatus = String(error).match(/上传返回\s+([1-5]\d{2})\b/)?.[1];
            throw legacyStatus ? storageFailure(Number(legacyStatus)) : error;
          } finally {
            signal.removeEventListener("abort", stop);
          }
          return;
        }
        const file = this.files.get(item.id);
        if (!file) throw uploadFailure("local", "\u8BF7\u91CD\u65B0\u9009\u62E9\u6E90\u6587\u4EF6");
        return new Promise((resolve, reject) => {
          const xhr = new XMLHttpRequest();
          let settled = false, loaded = 0;
          const clock = startUploadClock(deadlineAt, (error) => {
            finish(error);
            xhr.abort();
          });
          const stop = () => {
            finish(new DOMException("\u5DF2\u6682\u505C", "AbortError"));
            xhr.abort();
          };
          function finish(error) {
            if (settled) return;
            settled = true;
            clock.stop();
            signal.removeEventListener("abort", stop);
            error ? reject(error) : resolve();
          }
          try {
            xhr.open("PUT", lease.uploadUrl);
            Object.entries(lease.headers || {}).forEach(([key, value]) => xhr.setRequestHeader(key, String(value)));
            xhr.upload.onprogress = (event) => {
              if (event.loaded > loaded) {
                loaded = event.loaded;
                clock.activity();
              }
              if (event.lengthComputable) this.progress(item, event.loaded, event.total);
            };
            xhr.upload.onload = () => clock.activity();
            xhr.onreadystatechange = () => {
              if (xhr.readyState === 2) clock.activity();
            };
            xhr.onprogress = (event) => {
              if (event.loaded > 0) clock.activity();
            };
            xhr.onload = () => finish(xhr.status >= 200 && xhr.status < 300 ? void 0 : xhr.status ? storageFailure(xhr.status, xhr.responseText, xhr.getResponseHeader?.("Retry-After")) : uploadFailure("network", "\u7F51\u7EDC\u4E0A\u4F20\u5931\u8D25\uFF0C\u8BF7\u91CD\u8BD5"));
            xhr.onerror = () => finish(uploadFailure("network", "\u7F51\u7EDC\u4E0A\u4F20\u5931\u8D25\uFF0C\u8BF7\u91CD\u8BD5"));
            xhr.onabort = () => finish(new DOMException("\u5DF2\u6682\u505C", "AbortError"));
            signal.addEventListener("abort", stop, { once: true });
            if (signal.aborted) {
              stop();
              return;
            }
            xhr.send(file);
          } catch {
            finish(uploadFailure("local", "\u65E0\u6CD5\u53D1\u8D77\u5B58\u50A8\u4E0A\u4F20\uFF0C\u8BF7\u68C0\u67E5\u4E0A\u4F20\u5730\u5740\u6216\u8BF7\u6C42\u53C2\u6570"));
          }
        });
      }
      progress(item, loaded, total) {
        const transfer = this.transfers.get(item);
        if (transfer?.phase === "transferring" && loaded > transfer.loaded) {
          this.speed?.add(loaded - transfer.loaded);
          transfer.loaded = loaded;
        }
        item.progress = Math.min(99, Math.round(loaded / Math.max(1, total) * 100));
        this.emit(false);
      }
      packProgress(id, loaded) {
        const active = this.packTransfers.get(id);
        if (!active) return false;
        const { members, transfer } = active;
        if (loaded <= transfer.loaded) return true;
        this.speed?.add(loaded - transfer.loaded);
        transfer.loaded = loaded;
        let offset = 0;
        for (const item of members) {
          item.progress = Math.max(0, Math.min(99, Math.floor((loaded - offset) / item.size * 100)));
          offset += item.size;
        }
        this.emit(false);
        return true;
      }
      async releaseSpool(entry) {
        if (!entry.spool) return;
        entry.spool = void 0;
        await window.desktop.releasePack(entry.item.id);
      }
      async prepareUnit(entry, quota, signal, register) {
        const members = membersOf(entry);
        if (!entry.members) return (await this.preparePage(members, signal)).length > 0;
        const desktop = window.desktop;
        const key = entry.item.id;
        const ids = members.map((item) => item.nativeId);
        try {
          for (const item of members) item.status = "hashing";
          const pack = await bounded(() => desktop.preparePack(key, ids, Math.max(1, quota)), signal, 12e4, "\u8BFB\u53D6\u56FE\u7247\u5305\u8D85\u65F6\uFF0C\u8BF7\u68C0\u67E5\u672C\u673A\u78C1\u76D8");
          entry.spool = { id: pack.id, size: pack.size, sha256: pack.sha256 };
          let offset = 0;
          if (pack.entries.length !== members.length) throw Error("\u56FE\u7247\u5305\u6E05\u5355\u4E0E\u672C\u5730\u6587\u4EF6\u4E0D\u7B26");
          for (const [position, item] of members.entries()) {
            const row = pack.entries[position];
            if (row.id !== item.nativeId || row.offset !== offset || row.size !== item.size || !/^[a-f0-9]{64}$/.test(row.sha256) || item.sha256 && item.sha256 !== row.sha256)
              throw Error("\u6E90\u56FE\u7247\u5DF2\u53D8\u5316\uFF0C\u65E0\u6CD5\u7EE7\u7EED\u4E0A\u4F20 " + item.relativePath);
            offset += row.size;
            item.sha256 = row.sha256;
          }
          if (offset !== pack.size) throw Error("\u56FE\u7247\u5305\u957F\u5EA6\u4E0E\u672C\u5730\u6587\u4EF6\u4E0D\u7B26");
        } catch (error) {
          await desktop.releasePack(key);
          entry.spool = void 0;
          for (const item of members) {
            item.status = signal.aborted ? "pending" : "failed";
            item.progress = 0;
            item.error = signal.aborted ? void 0 : String(error);
            this.markCheckpoint(item);
          }
          this.emit(true, false);
          aborted(signal);
          return false;
        }
        try {
          const ready = await register(entry);
          if (!ready) await this.releaseSpool(entry);
          return ready;
        } catch (error) {
          await this.releaseSpool(entry);
          throw error;
        }
      }
      preparing(waiting) {
        this.state.telemetry = {
          ...this.state.telemetry,
          quota: this.state.telemetry?.quota ?? null,
          transferring: 0,
          confirming: 0,
          waiting,
          retrying: 0,
          bytesPerSecond: 0,
          phase: "preparing"
        };
        this.emit(false);
      }
      async transferGranted(entry, grant, queue, signal, update, deferConfirmation, lookahead) {
        const { item } = entry;
        const members = membersOf(entry);
        const transfer = { phase: "transferring", loaded: 0, images: members.length };
        this.transfers.set(item, transfer);
        const spool = entry.spool;
        if (spool) this.packTransfers.set(spool.id, { members, transfer });
        else if (item.nativeId) this.nativeTransfers.set(item.nativeId, item);
        for (const member of members) {
          member.status = "uploading";
          member.progress = 0;
          member.error = void 0;
        }
        update();
        try {
          const body = spool ? { ...item, nativeId: spool.id, size: spool.size } : item;
          const started = performance.now();
          try {
            await this.put(body, grant, signal);
            if (spool) lookahead?.recordPut(started, performance.now());
          } finally {
            if (spool) {
              this.packTransfers.delete(spool.id);
              await this.releaseSpool(entry);
            }
          }
          if (transfer.loaded < body.size) this.speed?.add(body.size - transfer.loaded);
          for (const member of members) member.progress = 99;
          if (deferConfirmation) {
            deferConfirmation(entry, grant);
            return;
          }
          transfer.phase = "confirming";
          update();
          const result = await this.control("/files/" + grant.fileId + "/complete", { leaseId: grant.leaseId }, signal);
          if (!result.file || !this.applyRemote(item, result.file)) {
            throw Object.assign(Error(item.error || "\u670D\u52A1\u5668\u5C1A\u672A\u786E\u8BA4\u56FE\u7247\u4E0A\u4F20\u6210\u529F"), { retryable: false });
          }
        } catch (error) {
          if (item.packLeaseId && deferConfirmation && (signal.aborted || isRetryable(error))) {
            deferConfirmation(entry, grant);
            return;
          }
          if (transfer.phase === "confirming" && !signal.aborted) {
            try {
              if (await this.recoverCompleted(item, signal)) return;
            } catch {
            }
          }
          const refresh = !signal.aborted && expiredSignature(error) && !entry.signatureRefreshed;
          await this.api("/files/" + grant.fileId + (signal.aborted || refresh ? "/release" : "/fail"), {
            leaseId: grant.leaseId,
            error: String(error)
          }).catch(() => {
          });
          item.packLeaseId = void 0;
          item.packRunId = void 0;
          if (signal.aborted) {
            item.status = "pending";
            item.progress = 0;
          } else if (refresh || isRetryable(error) && entry.attempts < this.options.retries) {
            if (refresh) {
              entry.signatureRefreshed = true;
              entry.readyAt = Date.now();
            } else entry.readyAt = Date.now() + retryDelay(error, entry.attempts++);
            item.status = "pending";
            item.progress = 0;
            queue.push(entry);
          } else {
            item.status = "failed";
            item.error = String(error);
          }
        } finally {
          if (spool && item.status !== "uploading") {
            for (const member of members) {
              member.status = item.status;
              member.progress = item.progress;
              member.error = item.error;
            }
          }
          for (const member of members) this.markCheckpoint(member);
          this.transfers.delete(item);
          if (item.nativeId) this.nativeTransfers.delete(item.nativeId);
          this.emit(true, false);
        }
      }
      async preparePage(batch, signal) {
        aborted(signal);
        if (window.desktop?.saveManifestPatch) await this.saveThrough(batch);
        aborted(signal);
        await runLimited(batch, async (item) => {
          try {
            aborted(signal);
            if (!item.fileId) {
              item.status = "hashing";
              this.emit(false);
              item.sha256 = await this.hash(item, signal);
            }
            aborted(signal);
            item.status = "pending";
          } catch (error) {
            if (signal.aborted) {
              item.status = "pending";
              item.progress = 0;
            } else {
              item.status = "failed";
              item.error = String(error);
            }
          }
          this.markCheckpoint(item);
        }, signal);
        aborted(signal);
        if (this.checkpointFailure) throw this.checkpointFailure;
        const unregistered = batch.filter((item) => !item.fileId && item.status !== "failed");
        if (unregistered.length) {
          const data = await this.control("/tasks/" + this.state.taskId + "/files", { files: unregistered.map((item) => ({
            clientId: item.id,
            name: item.name,
            relativePath: item.relativePath,
            size: item.size,
            contentType: item.contentType,
            sha256: item.sha256
          })) }, signal);
          aborted(signal);
          if (!Array.isArray(data.files)) throw Error("\u6587\u4EF6\u767B\u8BB0\u54CD\u5E94\u5F02\u5E38\uFF0C\u8BF7\u91CD\u8BD5\u5F53\u524D\u4EFB\u52A1");
          const byClientId = new Map(data.files.map((file) => [file.clientId, file]));
          for (const item of unregistered) {
            const file = byClientId.get(item.id);
            if (!file || typeof file.id !== "string" || !file.id) throw Error("\u90E8\u5206\u56FE\u7247\u5C1A\u672A\u786E\u8BA4\u767B\u8BB0\uFF0C\u8BF7\u91CD\u8BD5\u5F53\u524D\u4EFB\u52A1");
            item.fileId = file.id;
            this.applyRemote(item, file);
            this.markCheckpoint(item);
          }
          this.emit();
          if (window.desktop?.saveManifestPatch) await this.writeCheckpoint("progress");
          else await this.flushManifest();
        }
        aborted(signal);
        if (this.checkpointFailure) throw this.checkpointFailure;
        return batch.filter((item) => item.fileId && item.status !== "failed" && item.status !== "success" && !item.blocked);
      }
      async uploadBatch(items, pending, runId, signal, packed = false) {
        const queue = items.map((item) => ({ item, attempts: 0, readyAt: 0 }));
        const active = /* @__PURE__ */ new Set();
        let batchedConfirm = false;
        const receipts = /* @__PURE__ */ new Map();
        const confirming = /* @__PURE__ */ new Map();
        let confirmation;
        let confirmationError;
        let offset = packed ? 0 : Math.min(CHECKPOINT_PAGE_SIZE, pending.length), preparing = 0;
        let preparation;
        let next;
        let newlyPrepared = /* @__PURE__ */ new Set();
        const remaining = () => pending.length - offset + preparing;
        const lookahead = new PackLookahead();
        const producers = /* @__PURE__ */ new Set();
        const afterDisk = [];
        let writer, registrations = 0;
        let batchTimer, closed = false;
        let wake;
        const pulse = () => {
          wake?.();
          wake = void 0;
          preparation = void 0;
        };
        const stage = (entry) => new Promise((resolve, reject) => {
          writer = void 0;
          afterDisk.push({ entry, resolve, reject, time: performance.now() });
          pump();
        });
        const registerGroup = async (group) => {
          const members = group.flatMap((v) => membersOf(v.entry));
          const registered = new Set(await this.preparePage(members, signal));
          const pendingGroups = group.filter(({ entry }) => {
            const packMembers = membersOf(entry);
            const count = packMembers.filter((member) => registered.has(member)).length;
            if (count > 0 && count !== packMembers.length) throw Error("\u670D\u52A1\u5668\u8FD4\u56DE\u7684\u56FE\u7247\u5305\u6210\u5458\u72B6\u6001\u4E0D\u4E00\u81F4\uFF0C\u8BF7\u91CD\u65B0\u8BFB\u53D6\u4EFB\u52A1");
            return count > 0;
          });
          if (pendingGroups.length) {
            await this.control("/tasks/" + this.state.taskId + "/packs", { packs: pendingGroups.map(({ entry }) => ({
              sha256: entry.spool.sha256,
              members: membersOf(entry).map((item) => ({ fileId: item.fileId, sha256: item.sha256 }))
            })) }, signal);
          }
          for (const row of group) row.resolve(registered.has(row.entry.item));
        };
        const pump = () => {
          if (!packed) return;
          const t = performance.now(), quota = slots.quota ?? MAX_UPLOAD_SLOTS;
          if (closed || signal.aborted || next && "error" in next) {
            for (const row of afterDisk.splice(0)) row.reject(Error("\u5DF2\u505C\u6B62\u5907\u5305"));
            return;
          }
          const aheadTarget = lookahead.target(t);
          if (afterDisk.length && registrations < 2) {
            if (!active.size && !registrations && !queue.length || afterDisk.length >= 4 || t - afterDisk[0].time >= 80) {
              const group = afterDisk.splice(0, 4);
              registrations++;
              void registerGroup(group).catch((error) => {
                for (const row of group) row.reject(error);
              }).finally(() => {
                registrations--;
                pump();
              });
            } else if (!batchTimer) {
              batchTimer = setTimeout(() => {
                batchTimer = void 0;
                pump();
              }, Math.max(1, Math.ceil(81 - (t - afterDisk[0].time))));
            }
          }
          const readyCount = queue.filter((e) => !e.members || e.spool).length;
          if (!writer && readyCount + producers.size < aheadTarget && active.size + readyCount + producers.size < quota + 3) {
            const index = queue.findIndex((e) => e.members && !e.spool && e.readyAt <= Date.now());
            let entry;
            if (index >= 0) [entry] = queue.splice(index, 1);
            else if (offset < pending.length) {
              let members;
              try {
                members = nextPack(pending, offset);
              } catch (error) {
                next = { error };
                pulse();
                return;
              }
              offset += members.length;
              members.forEach((item, position) => {
                item.packKey = members[0].id;
                item.packPosition = position;
                this.markCheckpoint(item);
              });
              entry = { item: members[0], members: members.length > 1 ? members : void 0, attempts: 0, readyAt: 0 };
            }
            if (entry) {
              const item = entry;
              writer = item;
              preparing += membersOf(item).length;
              const begin = performance.now();
              const job = this.prepareUnit(item, quota, signal, stage).then((ok) => {
                if (ok) {
                  queue.push(item);
                  if (item.members) lookahead.recordPreparation(performance.now() - begin);
                }
              }, (error) => {
                next ??= { error };
              }).finally(() => {
                if (writer === item) writer = void 0;
                producers.delete(job);
                preparing -= membersOf(item).length;
                pulse();
                pump();
              });
              producers.add(job);
            }
          }
          if (producers.size && !preparation) preparation = new Promise((resolve) => {
            wake = resolve;
          });
        };
        const prefetch = () => {
          if (packed) {
            pump();
            return;
          }
          if (offset >= pending.length) return;
          const page = pending.slice(offset, offset + CHECKPOINT_PAGE_SIZE);
          offset += page.length;
          preparing = page.length;
          preparation = this.preparePage(page, signal).then(
            (ready) => {
              next = { items: ready };
            },
            (error) => {
              next = { error };
            }
          );
        };
        const speed = this.speed = new UploadSpeed();
        let slots = { quota: this.state.telemetry?.quota ?? null };
        prefetch();
        let nextPoll = 0, blockedUntil = 0, retryingControl = false;
        const publish = () => {
          if (signal.aborted) return;
          const transfers = [...this.transfers.values()];
          const inlineConfirming = transfers.filter((t) => t.phase === "confirming").length;
          const count = (entries) => Array.from(entries).reduce((total, entry) => total + membersOf(entry).length, 0);
          const confirmingCount = inlineConfirming + count([...receipts.values()].map((receipt) => receipt.entry)) + count(confirming.values());
          const activeLanes = transfers.length - inlineConfirming;
          const transferring = transfers.reduce((total, t) => total + (t.phase === "transferring" ? t.images : 0), 0);
          const retrying = count(queue.filter((entry) => entry.readyAt > Date.now()));
          const bytesPerSecond = speed.sample();
          this.state.telemetry = {
            ...slots,
            transferring,
            used: activeLanes + inlineConfirming + receipts.size,
            confirming: confirmingCount,
            waiting: count(queue) + remaining(),
            retrying,
            bytesPerSecond: transferring ? bytesPerSecond : 0,
            phase: transferring ? "transferring" : confirmingCount ? "confirming" : retryingControl || retrying ? "retrying" : !queue.length && preparing ? "preparing" : "waiting"
          };
          this.emit(false);
        };
        const timer = setInterval(publish, 500);
        const deferConfirmation = (entry, grant) => {
          entry.item.awaitingConfirmation = true;
          receipts.set(grant.fileId, { entry, grant });
        };
        const runConfirmation = () => {
          const entries = [...confirming.entries()].slice(0, 20);
          const packedReceipts = entries.filter(([, entry]) => entry.members).map(([fileId, { item }]) => ({
            fileId,
            leaseId: item.packLeaseId,
            runId: item.packRunId
          }));
          confirmation = this.control("/tasks/" + this.state.taskId + "/confirm-uploads", {
            fileIds: entries.map(([id]) => id),
            ...packedReceipts.length ? { packedReceipts } : {}
          }, signal).then((result) => {
            const files = new Map(result.files.map((file) => [file.id, file]));
            const retry = new Set(result.retry);
            for (const [id, entry] of entries) {
              const { item } = entry;
              const members = membersOf(entry);
              const retryUpload = retry.has(id);
              if (!retryUpload && members.some((member) => !files.has(member.fileId)))
                throw Error("\u670D\u52A1\u5668\u672A\u8FD4\u56DE\u5168\u90E8\u56FE\u7247\u786E\u8BA4\u7ED3\u679C\uFF0C\u8BF7\u7EE7\u7EED\u4EFB\u52A1\u6062\u590D");
              item.awaitingConfirmation = void 0;
              item.packLeaseId = void 0;
              item.packRunId = void 0;
              if (retryUpload) {
                if (entry.attempts < this.options.retries) {
                  for (const member of members) {
                    member.status = "pending";
                    member.progress = 0;
                  }
                  entry.readyAt = Date.now() + retryDelay(void 0, entry.attempts++);
                  queue.push(entry);
                } else {
                  for (const member of members) {
                    member.status = "failed";
                    member.progress = 0;
                    member.error = "R2 \u672A\u627E\u5230\u5339\u914D\u7684\u56FE\u7247\uFF0C\u8BF7\u91CD\u8BD5";
                  }
                }
              } else {
                for (const member of members) if (!this.applyRemote(member, files.get(member.fileId)))
                  throw Error("\u670D\u52A1\u5668\u672A\u786E\u8BA4\u56FE\u7247\u94FE\u63A5\uFF0C\u8BF7\u7EE7\u7EED\u4EFB\u52A1\u6062\u590D");
              }
              confirming.delete(id);
              for (const member of members) this.markCheckpoint(member);
            }
            this.emit(true, false);
          }).catch((error) => {
            confirmationError = error;
          }).finally(() => {
            confirmation = void 0;
            publish();
          });
        };
        const refill = async (fileIds) => {
          const lanes = queue.length + active.size + (packed ? producers.size : preparing ? 1 : 0);
          const demand = packed ? Math.min(MAX_UPLOAD_SLOTS, lanes + packedDemand(pending, offset, MAX_UPLOAD_SLOTS - lanes)) : Math.min(MAX_UPLOAD_SLOTS, queue.length + active.size + remaining());
          const sent = [...receipts.values()].slice(0, MAX_UPLOAD_SLOTS).map(({ grant }) => ({ fileId: grant.fileId, leaseId: grant.leaseId }));
          const result = await retryOperation(async () => {
            try {
              const response = await this.api("/tasks/" + this.state.taskId + "/upload-leases", { runId, fileIds, demand, ...packed ? { packed: true } : {}, ...sent.length ? { uploaded: sent } : {} }, signal);
              retryingControl = false;
              return response;
            } catch (error) {
              retryingControl = isRetryable(error);
              publish();
              throw error;
            }
          }, this.options.retries, signal);
          aborted(signal);
          if (this.checkpointFailure) throw this.checkpointFailure;
          batchedConfirm = Array.isArray(result.receipts);
          if (packed && !batchedConfirm) throw Error("\u670D\u52A1\u7AEF\u672A\u652F\u6301\u56FE\u7247\u5305\u786E\u8BA4\uFF0C\u8BF7\u5347\u7EA7\u670D\u52A1\u540E\u7EE7\u7EED");
          const acknowledged = new Set(result.receipts?.map((receipt) => receipt.fileId));
          for (const { fileId } of sent) {
            const pending2 = receipts.get(fileId);
            if (!pending2) continue;
            if (!acknowledged.has(fileId) && !pending2.entry.members) throw Error("\u4E0A\u4F20\u56DE\u6267\u5C1A\u672A\u4FDD\u5B58\uFF0C\u8BF7\u7EE7\u7EED\u4EFB\u52A1\u6062\u590D");
            receipts.delete(fileId);
            confirming.set(fileId, pending2.entry);
          }
          slots = {
            quota: result.quota,
            globalUsed: result.globalUsed,
            globalLimit: result.globalLimit,
            uploadingDevices: result.uploadingDevices
          };
          for (const unavailable of result.unavailable) {
            const index = queue.findIndex((entry2) => entry2.item.fileId === unavailable.fileId);
            if (index < 0) continue;
            const [entry] = queue.splice(index, 1);
            await this.releaseSpool(entry);
            if (entry.members && unavailable.file?.status === "success") {
              const recovery = await this.control("/tasks/" + this.state.taskId + "/confirm-uploads", { fileIds: [entry.item.fileId] }, signal);
              const files = new Map(recovery.files.map((f) => [f.id, f]));
              for (const member of entry.members) {
                if (!files.has(member.fileId) || !this.applyRemote(member, files.get(member.fileId)))
                  throw Error("\u56FE\u7247\u5305\u94FE\u63A5\u5C1A\u672A\u5168\u90E8\u786E\u8BA4\uFF0C\u8BF7\u7EE7\u7EED\u4EFB\u52A1\u6062\u590D");
              }
            } else {
              for (const item of membersOf(entry)) {
                if (!unavailable.file || !this.applyRemote(item, unavailable.file)) {
                  item.status = "failed";
                  item.error = "\u6587\u4EF6\u5DF2\u8FC7\u671F\u3001\u5220\u9664\u6216\u65E0\u6CD5\u7EE7\u7EED\u4E0A\u4F20";
                }
                this.markCheckpoint(item);
              }
            }
            newlyPrepared.delete(unavailable.fileId);
            this.emit(true, false);
          }
          if (packed && result.grants.length) {
            const leaders = [];
            for (const grant of result.grants) {
              const entry = queue.find((candidate) => candidate.item.fileId === grant.fileId);
              if (!entry) throw Error("\u670D\u52A1\u7AEF\u8FD4\u56DE\u4E86\u672A\u8BF7\u6C42\u7684\u4E0A\u4F20\u5305");
              entry.item.packRunId = runId;
              entry.item.packLeaseId = grant.leaseId;
              this.markCheckpoint(entry.item);
              leaders.push(entry.item);
            }
            await this.saveThrough(leaders);
            aborted(signal);
          }
          for (const grant of result.grants) {
            const index = queue.findIndex((entry2) => entry2.item.fileId === grant.fileId);
            if (index < 0) continue;
            const [entry] = queue.splice(index, 1);
            const operation = this.transferGranted(entry, grant, queue, signal, publish, batchedConfirm ? deferConfirmation : void 0, lookahead).finally(() => {
              active.delete(operation);
              publish();
            });
            active.add(operation);
            if (newlyPrepared.has(grant.fileId)) {
              newlyPrepared.clear();
              prefetch();
            }
          }
          if (!newlyPrepared.size && !preparation) prefetch();
          return result.grants.length > 0 || result.unavailable.length > 0;
        };
        try {
          publish();
          let sealed = !this.producer;
          while (!sealed || queue.length || active.size || preparation || receipts.size || confirming.size || confirmation || packed && offset < pending.length || next && "error" in next) {
            if (!sealed && this.producer) {
              const incoming = this.producer.read();
              this.state.items.push(...incoming.items);
              pending.push(...incoming.items);
              sealed = incoming.sealed;
              if (sealed && this.state.items.length !== this.producer.expected) throw Error("\u5C01\u5B58\u6E05\u5355\u4E0E\u672C\u6279\u5DF2\u751F\u6210\u56FE\u7247\u6570\u91CF\u4E0D\u7B26");
            }
            aborted(signal);
            if (this.checkpointFailure) throw this.checkpointFailure;
            if (confirmationError) throw confirmationError;
            if (confirming.size && !confirmation) runConfirmation();
            if (next && "error" in next) throw next.error;
            if (packed) prefetch();
            if (next && "items" in next && queue.length + active.size <= MAX_UPLOAD_SLOTS) {
              const prepared = next.items;
              queue.push(...prepared.map((item) => ({ item, attempts: 0, readyAt: 0 })));
              newlyPrepared = new Set(prepared.map((item) => item.fileId));
              next = void 0;
              preparation = void 0;
              preparing = 0;
              if (!newlyPrepared.size) prefetch();
            }
            if (!queue.length && !active.size && !receipts.size && !confirming.size && !confirmation) {
              if (!preparation) {
                if (sealed) break;
                await wait(150, signal);
                continue;
              }
              publish();
              await preparation;
              continue;
            }
            const now = Date.now();
            const ready = queue.filter((entry) => entry.readyAt <= now && (!entry.members || entry.spool)).slice(0, MAX_UPLOAD_SLOTS - active.size);
            const polling = now >= nextPoll;
            const canRefill = ready.length > 0 && now >= blockedUntil && active.size < (slots.quota ?? MAX_UPLOAD_SLOTS);
            if (polling || canRefill || receipts.size) {
              const candidateIds = (now >= blockedUntil ? ready : []).map((entry) => entry.item.fileId);
              const moved = await refill(candidateIds);
              nextPoll = Date.now() + 2e3;
              if (candidateIds.length && !moved) blockedUntil = Date.now() + 350 + Math.floor(Math.random() * 300);
              publish();
              continue;
            }
            const waitMs = ready.length && active.size < (slots.quota ?? MAX_UPLOAD_SLOTS) ? Math.max(40, Math.min(250, blockedUntil - now)) : Math.min(250, nextPoll - now);
            if (active.size || confirmation) {
              await Promise.race([...active, ...confirmation ? [confirmation] : [], ...preparation && !next ? [preparation] : [], wait(Math.max(0, waitMs), signal)]);
              if (!packed && queue.length) await wait(65, signal);
            } else await wait(waitMs, signal);
          }
        } finally {
          closed = true;
          clearTimeout(batchTimer);
          pump();
          await Promise.allSettled([...producers]);
          clearInterval(timer);
          await Promise.allSettled(active);
          await confirmation;
          if (receipts.size) {
            await this.api("/tasks/" + this.state.taskId + "/upload-leases", {
              runId,
              demand: 0,
              fileIds: [],
              ...packed ? { packed: true } : {},
              uploaded: [...receipts.values()].map(({ grant }) => ({ fileId: grant.fileId, leaseId: grant.leaseId }))
            }).catch(() => {
            });
          }
          await preparation;
          await Promise.all(queue.map((entry) => this.releaseSpool(entry)));
          this.speed = void 0;
          this.transfers.clear();
          this.nativeTransfers.clear();
        }
      }
      async runGroup(groupId, onlyIds) {
        if (this.running) return;
        if (this.state.missingCheckpointItems) throw Error("\u672C\u5730\u6E05\u5355\u7F3A\u5C11 " + this.state.missingCheckpointItems + " \u5F20\uFF0C\u8BF7\u91CD\u65B0\u9009\u62E9\u539F\u6765\u7684\u56FE\u7247\u6216\u6587\u4EF6\u5939");
        this.checkpointFailure = void 0;
        this.splitFinishedBatch();
        if (!groupId) throw Error("\u8BF7\u9009\u62E9\u4E1A\u52A1\u8D26\u53F7");
        if (this.state.taskId && this.state.groupId && this.state.groupId !== groupId) throw Error("\u5F53\u524D\u961F\u5217\u5C5E\u4E8E\u53E6\u4E00\u4E2A\u4E1A\u52A1\u8D26\u53F7\uFF0C\u8BF7\u5148\u6E05\u7A7A\u961F\u5217\u518D\u5207\u6362\u4E0A\u4F20");
        if (!this.state.items.length) return;
        this.running = true;
        this.drain = new Promise((resolve) => {
          this.resolveDrain = resolve;
        });
        this.state.groupId = groupId;
        const generation = ++this.generation;
        const controller = this.controller = new AbortController(), signal = controller.signal;
        this.state.status = "uploading";
        this.state.error = void 0;
        this.emit(true, true);
        let uploadRunId = crypto.randomUUID();
        try {
          await bounded(async () => {
            await window.desktop?.setUploadActive?.(true);
          }, signal, 5e3, "\u8F6F\u4EF6\u4EFB\u52A1\u72B6\u6001\u54CD\u5E94\u8D85\u65F6\uFF0C\u8BF7\u91CD\u542F\u8F6F\u4EF6");
          aborted(signal);
          let useBatch = this.options.batchUpload;
          const canPack = this.selectTransport();
          if (this.state.transportMode === "packed-v1" && !canPack) throw Error("\u6B64\u4EFB\u52A1\u9700\u8981\u652F\u6301\u56FE\u7247\u5305\u4E0A\u4F20\u7684\u684C\u9762\u7AEF\u53CA\u670D\u52A1\u7AEF\uFF0C\u8BF7\u66F4\u65B0\u540E\u7EE7\u7EED");
          if (useBatch) this.state.telemetry = {
            quota: null,
            transferring: 0,
            confirming: 0,
            waiting: 0,
            retrying: 0,
            bytesPerSecond: 0,
            phase: "preparing"
          };
          const initial = this.state.items.filter((item) => item.status !== "success" && !item.blocked && (!onlyIds || onlyIds.has(item.id)));
          const initialDemand = this.state.transportMode === "packed-v1" ? this.state.taskId ? 0 : packedDemand(initial, 0, MAX_UPLOAD_SLOTS) : Math.min(MAX_UPLOAD_SLOTS, initial.length);
          try {
            await this.control("/uploads/activity", {
              active: true,
              runId: uploadRunId,
              ...useBatch ? { demand: initialDemand } : {}
            }, signal);
          } catch (error) {
            if (error.status === 404) {
              uploadRunId = void 0;
              useBatch = false;
            } else throw error;
          }
          aborted(signal);
          if (this.state.transportMode === "packed-v1" && !useBatch) throw Error("\u670D\u52A1\u5668\u4E0A\u4F20\u8C03\u5EA6\u672A\u5C31\u7EEA\uFF0C\u8BF7\u91CD\u8BD5");
          if (this.state.taskId) {
            if (!this.freshGroup) await this.reconcile(signal);
            this.freshGroup = false;
            if (this.state.transportMode === "packed-v1") await this.replayPackReceipts(signal);
            await this.confirmRecovered(this.state.items, signal);
            if (this.splitFinishedBatch()) {
              this.state.groupId = groupId;
              this.state.status = "uploading";
              this.emit();
            }
          }
          this.state.batchMode = "chunked-v1";
          if (!this.state.taskId) this.state.clientTaskId ||= crypto.randomUUID();
          this.emit();
          await this.saveThrough(this.state.items.slice(0, CHECKPOINT_PAGE_SIZE));
          aborted(signal);
          if (!this.state.taskId) {
            const name = this.producer?.name || (this.state.groupTicket ? this.jobs[0]?.name : void 0) || "\u56FE\u7247\u4E0A\u4F20 " + (/* @__PURE__ */ new Date()).toLocaleString();
            const data = await this.control("/tasks", { groupId, clientTaskId: this.state.clientTaskId, name, ...this.producer ? { sourceClient: "mockup", expectedImages: this.producer.expected } : {} }, signal);
            if (this.producer && data.task.sourceClient !== "mockup") throw Error("\u4E91\u56FE\u540E\u7AEF\u5C1A\u672A\u542F\u7528\u5957\u56FE\u63A5\u5165");
            aborted(signal);
            this.state.taskId = data.task.id;
            this.freshGroup = false;
            this.emit();
            if (window.desktop?.saveManifestPatch) await this.writeCheckpoint("progress");
            else await this.flushManifest();
            const latestName = this.state.groupTicket && this.jobs[0]?.name;
            if (latestName && latestName !== (data.task.name ?? name))
              await this.api("/tasks/" + this.state.taskId, { name: latestName }, signal, "PATCH");
          }
          const retryPacks = new Set(onlyIds ? this.state.items.filter((item) => item.packKey && onlyIds.has(item.id)).map((item) => item.packKey) : []);
          const pending = this.state.items.filter((item) => item.status !== "success" && !item.blocked && (!onlyIds || onlyIds.has(item.id) || retryPacks.has(item.packKey)));
          if (useBatch && uploadRunId && (pending.length || this.producer)) {
            this.preparing(pending.length);
            if (this.state.transportMode === "packed-v1") await this.uploadBatch([], pending, uploadRunId, signal, true);
            else {
              const first = await this.preparePage(pending.slice(0, CHECKPOINT_PAGE_SIZE), signal);
              await this.uploadBatch(first, pending, uploadRunId, signal);
            }
          } else {
            for (let offset = 0; offset < pending.length; offset += CHECKPOINT_PAGE_SIZE) {
              const ready = await this.preparePage(pending.slice(offset, offset + CHECKPOINT_PAGE_SIZE), signal);
              await runLimited(ready, (item) => {
                if (this.checkpointFailure) throw this.checkpointFailure;
                return this.uploadItem(item, signal, uploadRunId);
              }, signal, MAX_UPLOAD_SLOTS);
              aborted(signal);
              if (window.desktop?.saveManifestPatch) await this.writeCheckpoint("progress");
              else await this.flushManifest();
            }
          }
          if (!signal.aborted) {
            this.state.status = this.state.items.some((i) => i.status === "pending" || i.status === "hashing" || i.status === "uploading") ? "paused" : "completed";
            if (this.options.notify && !this.state.groupTicket) {
              const success = this.state.items.filter((i) => i.status === "success").length, failed = this.state.items.filter((i) => i.status === "failed").length;
              if (window.desktop) void window.desktop.notifyCompletion?.(success, failed);
              else if (typeof Notification !== "undefined" && Notification.permission === "granted") new Notification("\u4E91\u56FE\u5DE5\u4F5C\u53F0", { body: "\u4E0A\u4F20\u7ED3\u675F\uFF1A\u6210\u529F " + success + " \u5F20\uFF0C\u5931\u8D25 " + failed + " \u5F20" });
            }
          }
        } catch (e) {
          if (!signal.aborted) {
            this.state.status = "error";
            this.state.error = String(e);
            this.emit(false, true);
          }
        } finally {
          try {
            if (this.apiBase) await this.api("/uploads/activity", { active: false, ...uploadRunId ? { runId: uploadRunId } : {} }).catch(() => {
            });
            if (generation === this.generation) {
              this.state.telemetry = void 0;
              this.emit();
              await this.flushManifest().catch(() => {
              });
              await bounded(async () => {
                await window.desktop?.setUploadActive?.(false);
              }, void 0, 5e3, "\u8F6F\u4EF6\u4EFB\u52A1\u72B6\u6001\u54CD\u5E94\u8D85\u65F6").catch(() => {
              });
              this.emit(false, true);
            }
          } finally {
            this.running = false;
            this.resolveDrain?.();
            this.resolveDrain = void 0;
            this.drain = void 0;
          }
        }
      }
      async selectDesktopImport(kind, files) {
        const owner = this.ownerId;
        if (!owner) throw Error("\u8BF7\u5148\u767B\u5F55");
        const selection = await window.desktop.selectImport(owner, kind, this.options.scanSubfolders, files);
        if (owner !== this.ownerId) {
          if (selection) await window.desktop?.discardImport?.(owner, selection.id);
          return;
        }
        return selection;
      }
      async discardDesktopImport(id) {
        if (this.ownerId) await window.desktop?.discardImport?.(this.ownerId, id);
      }
      async enqueueDesktopImport(id, name, groupId, targetId) {
        const owner = this.ownerId;
        if (!owner) throw Error("\u8BF7\u5148\u767B\u5F55");
        const jobs = await window.desktop.enqueueImport(owner, id, name, groupId, targetId);
        if (owner !== this.ownerId) return;
        if (!this.jobs.length && !this.state.groupTicket && this.state.items.some((i) => i.status !== "success")) this.legacyAhead = true;
        this.jobs = jobs;
        if (!this.legacyAhead && !this.state.groupTicket && !this.running && !this.flow) this.resetGroup();
        this.emit(false, true);
      }
      async renameDesktopTask(id, value) {
        const name = value.trim(), owner = this.ownerId, job = this.jobs.find((j) => j.id === id);
        if (!job || !owner) throw Error("\u4EFB\u52A1\u5DF2\u7ED3\u675F\uFF0C\u8BF7\u5237\u65B0\u8BB0\u5F55");
        if (!name || name.length > 200) throw Error("\u4EFB\u52A1\u540D\u79F0\u987B\u4E3A 1 \u81F3 200 \u4E2A\u5B57\u7B26");
        const remoteId = job.remoteId || (id === this.state.clientTaskId ? this.state.taskId : void 0);
        if (remoteId) await this.api("/tasks/" + remoteId, { name }, void 0, "PATCH");
        const desktop = window.desktop;
        let jobs;
        try {
          jobs = await desktop.renameWork(owner, id, name);
        } catch (error) {
          jobs = await desktop.listWork(owner);
          if (!remoteId || jobs.some((task) => task.id === id)) throw error;
        }
        if (owner !== this.ownerId) return;
        this.jobs = jobs;
        this.emit(false, true);
        if (!remoteId && id === this.state.clientTaskId && this.state.taskId)
          await this.api("/tasks/" + this.state.taskId, { name }, void 0, "PATCH");
      }
      resetGroup() {
        for (const item of this.state.items) if (item.previewUrl) URL.revokeObjectURL(item.previewUrl);
        this.files.clear();
        const head = this.jobs[0];
        this.state = { items: [], status: head ? head.finished ? "completed" : "ready" : "idle", groupId: head?.groupId, taskId: head?.remoteId, persistenceError: this.state.persistenceError };
        this.checkpoint.restore(this.state.items);
        this.checkpointFailure = void 0;
        this.freshGroup = false;
      }
      installGroup(files, recovered) {
        const head = this.jobs[0];
        if (!head?.ticket) throw Error("\u5F53\u524D\u5206\u7EC4\u6807\u8BC6\u7F3A\u5931");
        const matching = this.state.groupTicket === head.ticket;
        const saved = new Map(matching ? this.state.items.map((i) => [i.id, i]) : []);
        const items = files.map((f) => saved.get(f.id) ?? { ...f, nativeId: f.id, status: "pending", progress: 0 });
        const previous = this.state;
        this.state = { items, status: "ready", groupId: head.groupId, groupTicket: head.ticket, batchMode: "chunked-v1" };
        this.selectTransport();
        if (matching) this.state.transportMode = previous.transportMode;
        this.state.taskId = (matching ? previous.taskId : void 0) || head.remoteId;
        this.state.clientTaskId = head.id;
        this.checkpoint.restore(items);
        this.freshGroup = !recovered;
      }
      async runWorklist(groupId, onlyIds) {
        const desktop = window.desktop, owner = this.ownerId;
        try {
          this.jobs = await desktop.listWork(owner);
          if (this.stopFlow || owner !== this.ownerId) return;
          if (!this.legacyAhead && this.state.groupTicket && this.state.groupTicket !== this.jobs[0]?.ticket) this.resetGroup();
          if (!this.jobs.length || this.legacyAhead) {
            await this.runGroup(groupId, onlyIds);
            if (!this.jobs.length || this.stopFlow || this.state.status !== "completed" || this.state.items.some((i) => i.status !== "success")) return;
            this.legacyAhead = false;
            this.resetGroup();
            onlyIds = void 0;
          }
          while (!this.stopFlow && owner === this.ownerId) {
            const head = this.jobs[0];
            if (!head || head.finished) break;
            if (!head.ticket || this.state.groupTicket !== head.ticket || this.state.missingCheckpointItems) {
              this.state.status = "scanning";
              this.state.error = void 0;
              this.emit(false, true);
              const page = await desktop.openWorkGroup(owner);
              this.jobs = page.worklist;
              if (!page.files.length) {
                this.resetGroup();
                this.emit(false, true);
                if (head.completed && (this.jobs[0]?.id !== head.id || this.jobs[0].finished) && this.options.notify) void desktop.notifyCompletion?.(head.completed, 0);
                continue;
              }
              this.installGroup(page.files, !!page.recovered);
              if (this.stopFlow) {
                this.state.status = "paused";
                this.emit(false, true);
                return;
              }
            }
            await this.runGroup(head.groupId, onlyIds);
            onlyIds = void 0;
            if (this.stopFlow || this.state.status !== "completed") return;
            if (this.state.items.some((i) => i.status !== "success")) {
              this.state.status = "error";
              this.state.error = "\u672C\u7EC4\u4ECD\u6709\u5931\u8D25\u56FE\u7247\u3002\u91CD\u8BD5\u6210\u529F\u540E\u4F1A\u81EA\u52A8\u5904\u7406\u4E0B\u4E00\u7EC4\u3002";
              this.emit(false, true);
              return;
            }
            if (!this.state.taskId || !this.state.groupTicket) throw Error("\u5F53\u524D\u5206\u7EC4\u672A\u53D6\u5F97\u670D\u52A1\u7AEF\u4EFB\u52A1\u6807\u8BC6");
            await this.flushManifest();
            const total = this.jobs[0].completed + this.state.items.length;
            this.jobs = await desktop.finishWorkGroup(owner, head.id, this.state.groupTicket, this.state.taskId);
            if ((this.jobs[0]?.id !== head.id || this.jobs[0].finished) && this.options.notify) void desktop.notifyCompletion?.(total, 0);
            this.resetGroup();
            this.emit(false, true);
          }
        } catch (error) {
          if (!this.stopFlow) {
            this.state.status = "error";
            this.state.error = String(error);
            this.emit(false, true);
          }
        }
      }
      async start(groupId, onlyIds) {
        if (!window.desktop?.openWorkGroup) return this.runGroup(groupId, onlyIds);
        if (this.flow) return this.flow;
        this.stopFlow = false;
        this.flow = this.runWorklist(groupId, onlyIds);
        try {
          await this.flow;
        } finally {
          this.flow = void 0;
        }
      }
      async pause() {
        this.selectionEpoch++;
        this.stopFlow = true;
        if (this.flow && this.state.status === "scanning") await window.desktop?.stopWorkScan?.(this.ownerId);
        if (this.running || this.flow) {
          this.state.status = "paused";
          this.controller?.abort();
          this.emit(false, true);
          await this.drain;
          await this.flow;
        }
        if (this.persistTimer || this.saveInFlight) await this.flushManifest().catch(() => {
        });
      }
      async resume() {
        if (this.running) return;
        await this.start(this.state.groupId);
      }
      async retryFailed() {
        if (this.running) return;
        const failedIds = new Set(this.state.items.filter((i) => i.status === "failed").map((i) => i.id));
        for (const i of this.state.items) if (failedIds.has(i.id)) {
          i.status = "pending";
          i.error = void 0;
        }
        await this.start(this.state.groupId, failedIds);
      }
      async retryTask(taskId) {
        if (taskId !== this.state.taskId) throw Error("\u672C\u673A\u672A\u4FDD\u7559\u8BE5\u4EFB\u52A1\u6E90\u6587\u4EF6\uFF0C\u8BF7\u91CD\u65B0\u9009\u62E9\u539F\u56FE\u7247\u6587\u4EF6\u5939");
        await this.retryFailed();
      }
      cancel() {
        this.stopFlow = true;
        if (this.state.status === "scanning") void window.desktop?.stopWorkScan?.(this.ownerId);
        this.state.status = "cancelled";
        this.controller?.abort();
        this.emit(true, true);
      }
      async clear() {
        this.selectionEpoch++;
        if (this.running || this.flow) {
          this.cancel();
          await this.flow;
          await this.drain;
        }
        if (!this.legacyAhead && this.jobs[0]) this.jobs = await window.desktop.removeWork(this.ownerId, this.jobs[0].id);
        this.legacyAhead = false;
        this.resetGroup();
        this.emit(true, true);
      }
    };
  }
});

// D:/云图工作台/electron/checkpoint-db.cjs
var require_checkpoint_db = __commonJS({
  "D:/\u4E91\u56FE\u5DE5\u4F5C\u53F0/electron/checkpoint-db.cjs"(exports2, module2) {
    var { DatabaseSync: DatabaseSync2 } = require("node:sqlite");
    function openCheckpointDb2(file) {
      const db = new DatabaseSync2(file, { timeout: 3e3 });
      db.exec(`
  PRAGMA journal_mode=WAL;
  PRAGMA synchronous=FULL;
  PRAGMA wal_autocheckpoint=256;
  CREATE TABLE IF NOT EXISTS checkpoint (
   owner TEXT PRIMARY KEY, queueKey TEXT NOT NULL, expected INTEGER NOT NULL,
   saved INTEGER NOT NULL, meta TEXT NOT NULL
  );
  CREATE TABLE IF NOT EXISTS checkpoint_item (
   owner TEXT NOT NULL, position INTEGER NOT NULL, itemId TEXT NOT NULL,
   data TEXT NOT NULL, source TEXT,
   PRIMARY KEY(owner,position), UNIQUE(owner,itemId)
  ) WITHOUT ROWID;
  CREATE TABLE IF NOT EXISTS checkpoint_active (id INTEGER PRIMARY KEY CHECK(id=1), owner TEXT NOT NULL);
 `);
      const get = db.prepare("SELECT * FROM checkpoint WHERE owner=?");
      const getActive = db.prepare("SELECT owner FROM checkpoint_active WHERE id=1");
      const deleteRows = db.prepare("DELETE FROM checkpoint_item WHERE owner=?");
      const getRows = db.prepare("SELECT position,data,source FROM checkpoint_item WHERE owner=? ORDER BY position");
      const upsert = db.prepare(`INSERT INTO checkpoint_item(owner,position,itemId,data,source) VALUES(?,?,?,?,?)
  ON CONFLICT(owner,position) DO UPDATE SET data=excluded.data,source=excluded.source
  WHERE checkpoint_item.itemId=excluded.itemId AND
   (checkpoint_item.data IS NOT excluded.data OR checkpoint_item.source IS NOT excluded.source)`);
      const at = db.prepare("SELECT itemId FROM checkpoint_item WHERE owner=? AND position=?");
      const writeHeader = db.prepare(`INSERT INTO checkpoint(owner,queueKey,expected,saved,meta) VALUES(?,?,?,?,?)
  ON CONFLICT(owner) DO UPDATE SET queueKey=excluded.queueKey,expected=excluded.expected,saved=excluded.saved,meta=excluded.meta
  WHERE checkpoint.queueKey IS NOT excluded.queueKey OR checkpoint.expected IS NOT excluded.expected
   OR checkpoint.saved IS NOT excluded.saved OR checkpoint.meta IS NOT excluded.meta`);
      const setActive = db.prepare(`INSERT INTO checkpoint_active VALUES(1,?)
  ON CONFLICT(id) DO UPDATE SET owner=excluded.owner WHERE checkpoint_active.owner IS NOT excluded.owner`);
      return {
        save({ key, expected, meta, changes }) {
          const owner = meta.ownerId;
          db.exec("BEGIN IMMEDIATE");
          try {
            const current = get.get(owner);
            const replacing = current?.queueKey !== key;
            if (replacing && current) deleteRows.run(owner);
            let saved = replacing ? 0 : current.saved;
            if (saved > expected) throw Error("\u672C\u5730\u6E05\u5355\u7684\u56FE\u7247\u6570\u91CF\u4E0D\u80FD\u7F29\u51CF");
            for (const { position, item, source } of changes) {
              if (position > saved || position >= expected) throw Error("\u672C\u5730\u6E05\u5355\u7F3A\u5C11\u524D\u9762\u7684\u8BB0\u5F55");
              const result = upsert.run(owner, position, item.id, JSON.stringify(item), source ? JSON.stringify(source) : null);
              if (!result.changes && at.get(owner, position)?.itemId !== item.id) throw Error("\u672C\u5730\u6E05\u5355\u4E2D\u7684\u56FE\u7247\u7F16\u53F7\u5DF2\u53D8\u5316");
              if (position === saved) saved++;
            }
            writeHeader.run(owner, key, expected, saved, JSON.stringify(meta));
            setActive.run(owner);
            db.exec("COMMIT");
            return saved;
          } catch (error) {
            if (db.isTransaction) db.exec("ROLLBACK");
            if (error.errcode === 13) throw Error("\u672C\u5730\u8FDB\u5EA6\u5199\u5165\u5931\u8D25\uFF1A\u78C1\u76D8\u7A7A\u95F4\u4E0D\u8DB3\uFF0C\u8BF7\u91CA\u653E\u7A7A\u95F4\u540E\u7EE7\u7EED");
            throw error;
          }
        },
        load(owner) {
          owner ??= getActive.get()?.owner;
          if (!owner) return null;
          const header = get.get(owner);
          if (!header) return null;
          const items = [], sources = /* @__PURE__ */ new Map();
          for (const row of getRows.iterate(owner)) {
            if (row.position !== items.length) throw Error("\u672C\u5730\u4E0A\u4F20\u6E05\u5355\u4E0D\u5B8C\u6574");
            items.push(JSON.parse(row.data));
            if (row.source) {
              const source = JSON.parse(row.source);
              sources.set(source.id, source);
            }
          }
          if (items.length !== header.saved) throw Error("\u672C\u5730\u4E0A\u4F20\u6E05\u5355\u8BB0\u5F55\u6570\u4E0D\u7B26");
          return {
            ...JSON.parse(header.meta),
            items,
            sources: [...sources.values()],
            checkpointKey: header.queueKey,
            savedCount: header.saved,
            expectedCount: header.expected
          };
        },
        close: () => db.close(),
        connection: db
      };
    }
    module2.exports = { openCheckpointDb: openCheckpointDb2 };
  }
});

// D:/云图工作台/electron/pack-spool.cjs
var require_pack_spool = __commonJS({
  "D:/\u4E91\u56FE\u5DE5\u4F5C\u53F0/electron/pack-spool.cjs"(exports2, module2) {
    var fs2 = require("node:fs");
    var path2 = require("node:path");
    var { createHash, randomUUID } = require("node:crypto");
    var MAX_ENTRIES = 12;
    var MAX_PACK_BYTES = 24 * 1024 * 1024;
    var MAX_PUTS = 20;
    var LOOKAHEAD = 3;
    var SPOOL_NAME = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\.pack$/i;
    var IMAGE_TYPES = /* @__PURE__ */ new Set(["image/jpeg", "image/png", "image/webp"]);
    function createPackSpool2({ source, handles, directory, io = fs2.promises }) {
      const jobs = /* @__PURE__ */ new Map();
      const orphans = /* @__PURE__ */ new Map();
      const peaks = { peakBytes: 0, peakPacks: 0, peakReservedBytes: 0, peakOutstanding: 0 };
      let initialized, clearing;
      function stats() {
        let bytes = 0, packs = orphans.size, reservedBytes = 0;
        for (const size of orphans.values()) bytes += size;
        reservedBytes += bytes;
        for (const job of jobs.values()) {
          bytes += job.bytes;
          reservedBytes += job.reserved;
          if (job.created) packs++;
        }
        const outstanding = jobs.size + orphans.size;
        peaks.peakBytes = Math.max(peaks.peakBytes, bytes);
        peaks.peakPacks = Math.max(peaks.peakPacks, packs);
        peaks.peakReservedBytes = Math.max(peaks.peakReservedBytes, reservedBytes);
        peaks.peakOutstanding = Math.max(peaks.peakOutstanding, outstanding);
        return { bytes, packs, reservedBytes, outstanding, ...peaks };
      }
      async function sweep() {
        await io.mkdir(directory, { recursive: true, mode: 448 });
        if (!(await io.lstat(directory)).isDirectory()) throw Error("\u4E34\u65F6\u4E0A\u4F20\u76EE\u5F55\u65E0\u6548");
        for (const name of await io.readdir(directory)) {
          const file = path2.join(directory, name);
          if (!SPOOL_NAME.test(name)) throw Error("\u4E34\u65F6\u4E0A\u4F20\u76EE\u5F55\u5305\u542B\u672A\u77E5\u6587\u4EF6\uFF0C\u8BF7\u68C0\u67E5\u7F13\u5B58\u76EE\u5F55");
          const info = await io.lstat(file);
          if (!info.isFile()) throw Error("\u4E34\u65F6\u4E0A\u4F20\u6587\u4EF6\u65E0\u6548\uFF0C\u8BF7\u68C0\u67E5\u7F13\u5B58\u76EE\u5F55");
          orphans.set(name, info.size);
        }
        stats();
        for (const name of orphans.keys()) {
          await unlink(path2.join(directory, name));
          orphans.delete(name);
        }
      }
      function initialize() {
        if (!initialized) initialized = sweep().catch((error) => {
          initialized = void 0;
          throw error;
        });
        return initialized;
      }
      async function unlink(file) {
        try {
          await io.unlink(file);
        } catch (error) {
          if (error.code !== "ENOENT") throw error;
        }
      }
      function check(job) {
        if (job.cancelled) throw Error("\u4E34\u65F6\u4E0A\u4F20\u5305\u5236\u4F5C\u5DF2\u6682\u505C");
      }
      function checkFile(file, info) {
        if (!info.isFile() || info.size !== file.size || info.mtimeMs !== file.mtimeMs)
          throw Error("\u6E90\u6587\u4EF6\u5DF2\u53D8\u5316\uFF0C\u8BF7\u91CD\u65B0\u9009\u62E9");
      }
      async function copyEntry(job, output, id, file, wholeHash, buffer) {
        const selected = await io.lstat(file.path);
        checkFile(file, selected);
        const reader = await io.open(file.path, "r");
        const digest = createHash("sha256");
        const start = job.bytes;
        try {
          const opened = await reader.stat();
          checkFile(file, opened);
          if (opened.dev !== selected.dev || opened.ino !== selected.ino) throw Error("\u6E90\u6587\u4EF6\u5DF2\u53D8\u5316\uFF0C\u8BF7\u91CD\u65B0\u9009\u62E9");
          while (job.bytes - start < file.size) {
            check(job);
            const length = Math.min(buffer.length, file.size - (job.bytes - start));
            const { bytesRead } = await reader.read(buffer, 0, length, null);
            if (!bytesRead) throw Error("\u6E90\u6587\u4EF6\u5DF2\u53D8\u5316\uFF0C\u8BF7\u91CD\u65B0\u9009\u62E9");
            const chunk = buffer.subarray(0, bytesRead);
            digest.update(chunk);
            wholeHash.update(chunk);
            let written = 0;
            while (written < bytesRead) {
              check(job);
              const { bytesWritten } = await output.write(chunk, written, bytesRead - written, null);
              if (!bytesWritten) throw Error("\u4E34\u65F6\u5305\u5199\u5165\u5931\u8D25\uFF0C\u8BF7\u68C0\u67E5\u78C1\u76D8\u7A7A\u95F4");
              written += bytesWritten;
              job.bytes += bytesWritten;
              stats();
            }
          }
          checkFile(file, await reader.stat());
          await Promise.race([source(id), job.stopped]);
          return { id, offset: start, size: file.size, sha256: digest.digest("hex") };
        } finally {
          await reader.close();
        }
      }
      async function remove(job) {
        handles.delete(job.id);
        if (job.created) await unlink(job.path);
        jobs.delete(job.key);
      }
      async function build(job) {
        try {
          await initialize();
          const inputs = [];
          for (const id of job.ids) {
            check(job);
            const file = await Promise.race([source(id), job.stopped]);
            if (file.temporaryPack || file.preparedImage || !IMAGE_TYPES.has(file.contentType))
              throw Error("\u4E0A\u4F20\u5305\u53EA\u80FD\u5305\u542B\u5DF2\u9009\u62E9\u7684\u539F\u59CB\u56FE\u7247");
            if (!Number.isSafeInteger(file.size) || file.size < 1 || job.reserved + file.size > MAX_PACK_BYTES)
              throw Error("\u4E0A\u4F20\u5305\u6700\u591A 24 MiB\uFF0C\u8D85\u5927\u56FE\u7247\u8BF7\u5355\u72EC\u4E0A\u4F20");
            job.reserved += file.size;
            inputs.push(file);
          }
          check(job);
          stats();
          const output = await io.open(job.path, "wx", 384);
          job.created = true;
          stats();
          const entries = [], wholeHash = createHash("sha256");
          let info;
          try {
            const buffer = Buffer.allocUnsafe(Math.min(job.reserved, 256 * 1024));
            for (const [index, file] of inputs.entries())
              entries.push(await copyEntry(job, output, job.ids[index], file, wholeHash, buffer));
            info = await output.stat();
            if (info.size !== job.reserved) throw Error("\u4E34\u65F6\u4E0A\u4F20\u5305\u5927\u5C0F\u4E0D\u7B26");
          } finally {
            await output.close();
          }
          check(job);
          const sha256 = wholeHash.digest("hex");
          handles.set(job.id, {
            path: job.path,
            size: info.size,
            mtimeMs: info.mtimeMs,
            contentType: "application/octet-stream",
            temporaryPack: true,
            packKey: job.key,
            sha256
          });
          return { id: job.id, size: info.size, sha256, entries };
        } catch (error) {
          await remove(job);
          if (error.code === "ENOSPC" || error.code === "EDQUOT")
            throw Error("\u4E34\u65F6\u4E0A\u4F20\u5305\u5199\u5165\u5931\u8D25\uFF1A\u78C1\u76D8\u7A7A\u95F4\u4E0D\u8DB3\uFF0C\u8BF7\u91CA\u653E\u7A7A\u95F4\u540E\u7EE7\u7EED");
          throw error;
        }
      }
      async function prepare(key, ids, quota) {
        if (typeof key !== "string" || !/^[a-zA-Z0-9_-]{1,150}$/.test(key) || !Array.isArray(ids) || !ids.length || ids.length > MAX_ENTRIES || ids.some((id2) => typeof id2 !== "string" || !id2.length || id2.length > 150) || !Number.isInteger(quota) || quota < 1 || quota > MAX_PUTS) throw Error("\u4E0A\u4F20\u5305\u53C2\u6570\u65E0\u6548");
        if (clearing) throw Error("\u6B63\u5728\u56DE\u6536\u4E34\u65F6\u4E0A\u4F20\u5305");
        const existing = jobs.get(key);
        if (existing) {
          if (existing.cancelled || ids.length !== existing.ids.length || ids.some((id2, i) => existing.ids[i] !== id2))
            throw Error("\u4E0A\u4F20\u5305\u5DF2\u53D6\u6D88\u6216\u6210\u5458\u53D1\u751F\u53D8\u5316");
          return existing.promise;
        }
        if (jobs.size >= quota + LOOKAHEAD) throw Error("\u4E34\u65F6\u4E0A\u4F20\u5305\u5DF2\u8FBE\u5230\u5E76\u53D1\u5BB9\u91CF\uFF0C\u8BF7\u7B49\u5F85\u4E0A\u4F20\u5B8C\u6210");
        const id = randomUUID();
        const job = {
          key,
          id,
          ids: [...ids],
          path: path2.join(directory, id + ".pack"),
          bytes: 0,
          reserved: 0,
          created: false,
          cancelled: false
        };
        job.stopped = new Promise((_resolve, reject) => {
          job.stop = reject;
        });
        void job.stopped.catch(() => {
        });
        jobs.set(key, job);
        stats();
        job.promise = build(job);
        return job.promise;
      }
      async function release(key, expectedId) {
        const job = jobs.get(key);
        if (!job || expectedId !== void 0 && job.id !== expectedId) return false;
        if (!job.releasing) {
          job.cancelled = true;
          job.stop(Error("\u4E34\u65F6\u4E0A\u4F20\u5305\u5236\u4F5C\u5DF2\u6682\u505C"));
          job.releasing = (async () => {
            try {
              await job.promise;
            } catch {
            }
            if (jobs.get(key) === job) await remove(job);
            return true;
          })().finally(() => {
            job.releasing = void 0;
          });
        }
        return job.releasing;
      }
      function clear() {
        if (!clearing) clearing = Promise.allSettled([...jobs.keys()].map((key) => release(key))).then((results) => {
          for (const result of results) if (result.status === "rejected") throw result.reason;
        }).finally(() => {
          clearing = void 0;
        });
        return clearing;
      }
      return { initialize, prepare, release, clear, stats };
    }
    module2.exports = { createPackSpool: createPackSpool2, MAX_PACK_BYTES, MAX_ENTRIES };
  }
});

// D:/云图工作台/electron/native-upload.cjs
var require_native_upload = __commonJS({
  "D:/\u4E91\u56FE\u5DE5\u4F5C\u53F0/electron/native-upload.cjs"(exports2, module2) {
    var fs2 = require("node:fs");
    var https = require("node:https");
    var { startUploadClock: startUploadClock2, storageFailure: storageFailure2, uploadFailure: uploadFailure2 } = (init_upload_policy(), __toCommonJS(upload_policy_exports));
    function uploadHeaders2(file, target, headers) {
      const verified = { "content-length": file.size };
      for (const [key, value] of Object.entries(headers || {})) {
        const name = key.toLowerCase();
        if (!/^(content-type|x-amz-[a-z0-9-]+)$/.test(name) || typeof value !== "string" || /[\r\n]/.test(value) || Object.hasOwn(verified, name))
          throw uploadFailure2("local", "\u4E0A\u4F20\u8BF7\u6C42\u5934\u65E0\u6548\uFF0C\u8BF7\u8054\u7CFB\u7BA1\u7406\u5458");
        verified[name] = value;
      }
      const checksum = "x-amz-checksum-sha256";
      if (file.temporaryPack) {
        const signed = target.searchParams.get("X-Amz-SignedHeaders")?.split(";") || [];
        if (verified["content-type"] !== "application/octet-stream" || !signed.includes("content-type") || !signed.includes(checksum) || !/^[a-f\d]{64}$/.test(file.sha256) || verified[checksum] !== Buffer.from(file.sha256, "hex").toString("base64"))
          throw uploadFailure2("local", "\u4E34\u65F6\u4E0A\u4F20\u5305\u7684\u7B7E\u540D\u3001\u7C7B\u578B\u6216\u6821\u9A8C\u503C\u4E0E\u672C\u673A\u8BB0\u5F55\u4E0D\u7B26");
      } else if (Object.hasOwn(verified, checksum)) {
        throw uploadFailure2("local", "\u539F\u56FE\u4E0A\u4F20\u8BF7\u6C42\u5305\u542B\u610F\u5916\u7684\u56FE\u7247\u5305\u6821\u9A8C\u503C");
      }
      return verified;
    }
    function createUploadGate2(limit = 20, slots = /* @__PURE__ */ new Map(), sourceTimeoutMs = 15e3) {
      return { slots, async run(id, prepare, transfer) {
        if (slots.has(id)) throw uploadFailure2("local", "\u8BE5\u6587\u4EF6\u6B63\u5728\u4E0A\u4F20");
        if (slots.size >= limit) throw uploadFailure2("local", "\u5BA2\u6237\u7AEF\u5E76\u53D1\u4E0A\u9650\u4E3A " + limit);
        let rejectCancellation;
        const cancelled = new Promise((_resolve, reject) => {
          rejectCancellation = reject;
        });
        void cancelled.catch(() => {
        });
        const slot = {
          cancelled: null,
          request: null,
          destroy(error = Error("\u4E0A\u4F20\u5DF2\u6682\u505C")) {
            if (this.cancelled) return;
            this.cancelled = error;
            rejectCancellation(error);
            this.request?.destroy(error);
          },
          setRequest(request) {
            this.request = request;
            if (this.cancelled) request.destroy(this.cancelled);
          }
        };
        slots.set(id, slot);
        const timer = setTimeout(() => slot.destroy(uploadFailure2("timeout", "\u6E90\u6587\u4EF6\u8BFB\u53D6\u8D85\u65F6\uFF0C\u8BF7\u68C0\u67E5\u78C1\u76D8")), sourceTimeoutMs);
        try {
          const source = await Promise.race([Promise.resolve(prepare()), cancelled]);
          clearTimeout(timer);
          if (slot.cancelled) throw slot.cancelled;
          return await Promise.race([Promise.resolve(transfer(source, slot)), cancelled]);
        } finally {
          clearTimeout(timer);
          if (slots.get(id) === slot) slots.delete(id);
        }
      } };
    }
    var NETWORK_ERRORS = /* @__PURE__ */ new Set(["ECONNRESET", "ETIMEDOUT", "EPIPE", "EAI_AGAIN", "ECONNREFUSED", "ENOTFOUND", "ENETUNREACH", "EHOSTUNREACH", "ECONNABORTED", "ERR_STREAM_PREMATURE_CLOSE"]);
    function uploadNativeFile2({ target, file, headers, slot, deadlineAt, onProgress, request = https.request, createReadStream = fs2.createReadStream }) {
      return new Promise((resolve, reject) => {
        let req, reader, settled = false, loaded = 0, lastReport = 0;
        const clock = startUploadClock2(deadlineAt, (error) => done(error));
        function done(error) {
          if (settled) return;
          settled = true;
          clock.stop();
          reader?.destroy();
          if (error) {
            req?.destroy();
            reject(error);
          } else resolve();
        }
        function connected() {
          if (settled || reader) return;
          clock.activity();
          try {
            reader = createReadStream(file.path);
          } catch {
            done(uploadFailure2("local", "\u65E0\u6CD5\u8BFB\u53D6\u6E90\u6587\u4EF6\uFF0C\u8BF7\u91CD\u65B0\u9009\u62E9"));
            return;
          }
          reader.on("error", () => done(uploadFailure2("local", "\u65E0\u6CD5\u8BFB\u53D6\u6E90\u6587\u4EF6\uFF0C\u8BF7\u91CD\u65B0\u9009\u62E9")));
          reader.on("data", (chunk) => {
            if (!chunk.length) return;
            loaded += chunk.length;
            clock.activity();
            if (Date.now() - lastReport > 100 || loaded === file.size) {
              lastReport = Date.now();
              onProgress(loaded, file.size);
            }
          });
          reader.pipe(req);
        }
        try {
          req = request(target, { method: "PUT", headers }, (response) => {
            clock.activity();
            const status = response.statusCode || 0;
            const success = status >= 200 && status < 300;
            let body = "";
            if (!success) {
              reader?.unpipe(req);
              reader?.destroy();
            }
            response.on("data", (chunk) => {
              clock.activity();
              if (!success && body.length < 8192) body += chunk.toString().slice(0, 8192 - body.length);
            });
            response.on("end", () => done(success ? void 0 : storageFailure2(status, body, response.headers["retry-after"])));
            response.on("aborted", () => done(uploadFailure2("network", "\u5B58\u50A8\u8FDE\u63A5\u4E2D\u65AD\uFF0C\u8BF7\u91CD\u8BD5")));
            response.on("error", () => done(uploadFailure2("network", "\u5B58\u50A8\u8FDE\u63A5\u4E2D\u65AD\uFF0C\u8BF7\u91CD\u8BD5")));
            response.resume();
          });
          req.on("error", (error) => done(error.kind || slot.cancelled ? error : NETWORK_ERRORS.has(error.code) ? uploadFailure2("network", "\u5B58\u50A8\u7F51\u7EDC\u8FDE\u63A5\u5931\u8D25\uFF0C\u8BF7\u91CD\u8BD5") : uploadFailure2("local", "\u65E0\u6CD5\u8FDE\u63A5\u5B58\u50A8\uFF0C\u8BF7\u68C0\u67E5\u7F51\u7EDC\u5B89\u5168\u8BBE\u7F6E\u6216\u4E0A\u4F20\u5730\u5740")));
          req.on("socket", (socket) => {
            if (req.reusedSocket) connected();
            else socket.once("secureConnect", connected);
          });
          slot.setRequest(req);
          if (slot.cancelled) {
            done(slot.cancelled);
            return;
          }
          req.flushHeaders();
        } catch {
          done(uploadFailure2("local", "\u65E0\u6CD5\u53D1\u8D77\u5B58\u50A8\u4E0A\u4F20\uFF0C\u8BF7\u68C0\u67E5\u4E0A\u4F20\u5730\u5740\u6216\u8BF7\u6C42\u53C2\u6570"));
        }
      });
    }
    async function uploadIpcResult(operation) {
      try {
        await operation();
        return { ok: true };
      } catch (error) {
        return { ok: false, error: { kind: error?.kind || "local", message: error?.kind ? error.message : "\u672C\u5730\u4E0A\u4F20\u672A\u80FD\u542F\u52A8\uFF0C\u8BF7\u91CD\u8BD5\u6216\u91CD\u542F\u8F6F\u4EF6", status: error?.status, retryAfter: error?.retryAfter } };
      }
    }
    module2.exports = { createUploadGate: createUploadGate2, uploadNativeFile: uploadNativeFile2, uploadIpcResult, uploadHeaders: uploadHeaders2 };
  }
});

// D:/云图工作台/electron/security.cjs
var require_security = __commonJS({
  "D:/\u4E91\u56FE\u5DE5\u4F5C\u53F0/electron/security.cjs"(exports2, module2) {
    function validateUploadTarget2(url, host) {
      const target = new URL(url);
      if (target.protocol !== "https:" || target.hostname !== host || target.port || target.username || target.password || target.hash || !target.searchParams.has("X-Amz-Signature")) throw Error("\u4E0A\u4F20\u5730\u5740\u4E0D\u53D7\u4FE1\u4EFB");
      return target;
    }
    module2.exports = { validateUploadTarget: validateUploadTarget2 };
    function localDocument(url) {
      const { fileURLToPath } = require("node:url");
      const path2 = require("node:path");
      const parsed = new URL(url);
      if (parsed.protocol !== "file:" || parsed.host || parsed.search || parsed.hash) throw Error("Invalid local document");
      const value = fileURLToPath(parsed, { windows: process.platform === "win32" });
      if (value.includes("\0")) throw Error("Invalid local document");
      return process.platform === "win32" ? path2.win32.normalize(value).toLowerCase() : path2.normalize(value);
    }
    function assertTrustedSender(event, win, expectedURL) {
      if (!win || win.isDestroyed?.() || event.sender !== win.webContents || event.senderFrame !== win.webContents.mainFrame) throw Error("Invalid IPC sender");
      try {
        const expected = localDocument(expectedURL);
        if (localDocument(event.sender.getURL()) === expected && localDocument(event.senderFrame.url) === expected) return;
      } catch {
      }
      throw Error("Invalid IPC sender");
    }
    module2.exports.assertTrustedSender = assertTrustedSender;
  }
});

// D:/云图工作台/server.json
var require_server = __commonJS({
  "D:/\u4E91\u56FE\u5DE5\u4F5C\u53F0/server.json"(exports2, module2) {
    module2.exports = { apiBase: "https://yuntu-workbench.gy1207981728.workers.dev", uploadHost: "e4ae0f44249c105791d1e64969abc669.r2.cloudflarestorage.com" };
  }
});

// D:/云图工作台/electron/mockup-progress.cjs
var require_mockup_progress = __commonJS({
  "D:/\u4E91\u56FE\u5DE5\u4F5C\u53F0/electron/mockup-progress.cjs"(exports2, module2) {
    "use strict";
    function createCounts(slots, artworks) {
      if (!Number.isSafeInteger(artworks) || artworks < 1 || !slots.length || slots.some((n) => !Number.isInteger(n) || n < 1 || n > 9)) throw Error("\u672C\u6279\u56FE\u4F4D\u65E0\u6548");
      const total = artworks * slots.reduce((n, s) => n + s, 0);
      const membership = new Uint32Array(total), seen = new Uint8Array(Math.ceil(total / 8));
      const perSet = new Uint8Array(slots.length * artworks);
      let image = 0, set = 0;
      for (const width of slots) for (let art = 0; art < artworks; art++) {
        membership.fill(set++, image, image + width);
        image += width;
      }
      let confirmed = 0, completeSets = 0, partialSets = 0;
      return { total, confirm(number) {
        if (!Number.isSafeInteger(number) || number < 1 || number > total) throw Error("\u56FE\u7247\u7F16\u53F7\u8D85\u51FA\u672C\u6279\u8303\u56F4");
        const i = number - 1, byte = i >>> 3, mask = 1 << (i & 7);
        if (seen[byte] & mask) return false;
        seen[byte] |= mask;
        const set2 = membership[i], width = slots[Math.floor(set2 / artworks)];
        if (!perSet[set2]) partialSets++;
        if (++perSet[set2] === width) {
          completeSets++;
          partialSets--;
        }
        confirmed++;
        return true;
      }, snapshot: () => ({ confirmed, completeSets, partialSets }) };
    }
    module2.exports = { createCounts };
  }
});

// D:/云图工作台/electron/workbench/desktop/mockup-worker.cjs
var fs = require("node:fs");
var path = require("node:path");
var { createHash: createHashTop } = require("node:crypto");
var { DatabaseSync } = require("node:sqlite");
var { createInterface } = require("node:readline");
var { UploadEngine: UploadEngine2 } = (init_upload(), __toCommonJS(upload_exports));
var { openCheckpointDb } = require_checkpoint_db();
var { createPackSpool } = require_pack_spool();
var { createUploadGate, uploadHeaders, uploadNativeFile } = require_native_upload();
var { validateUploadTarget } = require_security();
var config = require_server();
var activeEngine;
var pausing = false;
function toMtimeMs(ns) {
  let sec = ns / 1000000000n, nsec = ns % 1000000000n;
  if (nsec < 0n) {
    sec -= 1n;
    nsec += 1000000000n;
  }
  return Number(sec) * 1000 + Number(nsec) / 1e6;
}
function hashFileSync(filename) {
  const hash = createHashTop("sha256");
  const fd = fs.openSync(filename, "r");
  try {
    const buf = Buffer.allocUnsafe(256 * 1024);
    let bytesRead;
    while ((bytesRead = fs.readSync(fd, buf, 0, buf.length, null)) > 0) {
      hash.update(buf.subarray(0, bytesRead));
    }
  } finally {
    fs.closeSync(fd);
  }
  return hash.digest("hex");
}
function hashFileAsync(filename) {
  return new Promise((resolve, reject) => {
    const hash = createHashTop("sha256");
    const stream = fs.createReadStream(filename);
    stream.on("error", reject);
    stream.on("data", (chunk) => hash.update(chunk));
    stream.on("end", () => resolve(hash.digest("hex")));
  });
}
function writeJsonDurable(tmpPath, targetPath, payload) {
  const content = Buffer.from(JSON.stringify(payload), "utf8");
  const fd = fs.openSync(tmpPath, "w");
  try {
    let offset = 0;
    while (offset < content.length) {
      offset += fs.writeSync(fd, content, offset, content.length - offset);
    }
    fs.fsyncSync(fd);
  } finally {
    fs.closeSync(fd);
  }
  fs.renameSync(tmpPath, targetPath);
}
async function uploadBatch(root, auth) {
  const batch = JSON.parse(fs.readFileSync(path.join(root, "upload-plan.json"), "utf8"));
  if (batch.owner !== auth.owner || !auth.token || batch.exportId !== path.basename(root)) throw Error("\u4E91\u56FE\u6279\u6B21\u6216\u8D26\u53F7\u4E0D\u7B26");
  const persistent = Object.hasOwn(batch, "localOutput");
  const images = persistent ? path.resolve(batch.localOutput) : path.join(root, "images");
  if (fs.realpathSync.native(images).toLowerCase() !== images.toLowerCase()) throw Error("\u672C\u6279\u6210\u54C1\u76EE\u5F55\u5DF2\u79FB\u52A8");
  const render = new DatabaseSync(path.join(root, "spool.sqlite3"), { readOnly: true, timeout: 5e3 });
  const checkpoint = openCheckpointDb(path.join(root, "cloud.sqlite3"));
  const handles = /* @__PURE__ */ new Map();
  const gate = createUploadGate();
  let progress;
  const query = render.prepare(`SELECT a.seq,f.number,f.size,f.sha,f.file,CAST(f.modified AS TEXT) modified,
    ${persistent ? "s.path" : "NULL"} AS localPath FROM cloud_arrivals a JOIN files f ON f.number=a.number
    ${persistent ? "JOIN cloud_sources s ON s.number=f.number" : ""} WHERE a.seq>? ORDER BY a.seq LIMIT 240`);
  const source = async (id) => {
    const file = handles.get(id);
    if (!file) throw Error("\u672C\u6279\u7F3A\u5C11\u5DF2\u767B\u8BB0\u6210\u54C1");
    if (persistent && !file.temporaryPack && (await fs.promises.realpath(file.path)).toLowerCase() !== file.path.toLowerCase())
      throw Error("\u672C\u6279\u6210\u54C1\u8DEF\u5F84\u5DF2\u6539\u53D8");
    const st = await fs.promises.lstat(file.path);
    if (!st.isFile() || st.size !== file.size) throw Error("\u6210\u54C1\u53D1\u751F\u53D8\u5316\uFF0C\u8BF7\u68C0\u67E5\u672C\u6279\u8BB0\u5F55");
    if (st.mtimeMs !== file.mtimeMs) {
      if (!file.sha256 || (await hashFileAsync(file.path)) !== file.sha256)
        throw Error("\u6210\u54C1\u53D1\u751F\u53D8\u5316\uFF0C\u8BF7\u68C0\u67E5\u672C\u6279\u8BB0\u5F55");
      const after = await fs.promises.lstat(file.path);
      if (!after.isFile() || after.size !== file.size || after.mtimeMs !== st.mtimeMs)
        throw Error("\u6210\u54C1\u53D1\u751F\u53D8\u5316\uFF0C\u8BF7\u68C0\u67E5\u672C\u6279\u8BB0\u5F55");
      file.mtimeMs = st.mtimeMs;
    }
    return file;
  };
  const spool = createPackSpool({ directory: path.join(root, "packs"), handles, source });
  const load = () => {
    const saved = checkpoint.load(auth.owner);
    if (saved) saved.expectedCount = saved.savedCount;
    return saved;
  };
  let engine, reporter;
  try {
    let read = function() {
      const items = [];
      let records;
      do {
        records = query.all(cursor);
        for (const r of records) {
          const id = String(r.number);
          const filename = persistent ? path.resolve(r.localPath) : path.join(images, id + ".jpg");
          if (persistent) {
            const relative = path.relative(images, filename);
            if (!relative || relative.split(path.sep)[0] === ".." || path.isAbsolute(relative) || path.extname(filename).toLowerCase() !== ".jpg" || fs.realpathSync.native(filename).toLowerCase() !== filename.toLowerCase())
              throw Error("\u672C\u6279 JPG \u4E0D\u5728\u539F\u4FDD\u5B58\u76EE\u5F55\u5185");
          }
          let st = fs.lstatSync(filename, { bigint: true });
          if (!st.isFile() || st.size !== BigInt(r.size)) throw Error("\u672C\u6279\u6587\u4EF6\u5DF2\u7F3A\u5931\u6216\u53D8\u5316");
          if (st.mtimeNs.toString() !== r.modified) {
            if (hashFileSync(filename) !== r.sha) throw Error("\u672C\u6279\u6210\u54C1\u5DF2\u88AB\u66FF\u6362");
            const after = fs.lstatSync(filename, { bigint: true });
            if (!after.isFile() || after.size !== BigInt(r.size) || after.mtimeNs !== st.mtimeNs)
              throw Error("\u672C\u6279\u6210\u54C1\u5DF2\u88AB\u66FF\u6362");
            st = after;
          }
          const existing = known.get(id);
          if (existing && (existing.sha256 !== r.sha || existing.size !== r.size || existing.relativePath !== r.file))
            throw Error("\u65AD\u70B9\u8BB0\u5F55\u4E0E\u5957\u56FE\u6210\u54C1\u4E0D\u7B26");
          handles.set(id, { path: filename, size: r.size, mtimeMs: toMtimeMs(st.mtimeNs), sha256: r.sha, contentType: "image/jpeg" });
          if (!existing) {
            const item = {
              id,
              nativeId: id,
              name: path.posix.basename(r.file),
              relativePath: r.file,
              size: r.size,
              sha256: r.sha,
              contentType: "image/jpeg",
              status: "pending",
              progress: 0
            };
            known.set(id, item);
            items.push(item);
          }
          cursor = r.seq;
        }
      } while (records.length === 240 && !items.length);
      return { items, sealed: known.size === batch.imageCount && fs.existsSync(path.join(root, "items.json")) };
    };
    await spool.initialize();
    global.window = { desktop: {
      getConfig: async () => ({ ...config, deviceId: auth.deviceId }),
      loadManifest: async () => load(),
      saveManifestPatch: async (patch) => checkpoint.save(patch),
      onUploadProgress: (fn) => {
        progress = fn;
      },
      preparePack: (...args) => spool.prepare(...args),
      releasePack: (key) => spool.release(key),
      abortUpload: async (id) => gate.slots.get(id)?.destroy(),
      upload: async ({ fileId, url, headers, deadlineAt }) => gate.run(fileId, () => source(fileId), async (file, slot) => {
        const target = validateUploadTarget(url, config.uploadHost);
        await uploadNativeFile({
          file,
          target,
          headers: uploadHeaders(file, target, headers),
          deadlineAt,
          slot,
          onProgress: (loaded, total2) => progress?.({ fileId, loaded, total: total2 })
        });
        if (file.temporaryPack) await spool.release(file.packKey, fileId);
      })
    } };
    const { createCounts } = require_mockup_progress();
    let total = 0;
    const groups = batch.slots.map((width, index) => {
      const start = total;
      const counts = createCounts([width], batch.groupArtworks?.[index] ?? batch.artworks);
      total += counts.total;
      return { start, end: total, counts };
    });
    if (total !== batch.imageCount) throw Error("\u672C\u6279\u5957\u56FE\u6570\u91CF\u4E0E\u56FE\u4F4D\u8BBE\u7F6E\u4E0D\u4E00\u81F4");
    const confirm = (id) => {
      const number = Number(id);
      const group = groups.find((group2) => number <= group2.end);
      if (!group) throw Error("\u56FE\u7247\u7F16\u53F7\u8D85\u51FA\u672C\u6279\u8303\u56F4");
      group.counts.confirm(number - group.start);
    };
    const report = () => {
      const groupConfirmed = groups.map((g) => g.counts.snapshot());
      const counts = groupConfirmed.reduce((sum, group) => {
        for (const key of Object.keys(sum)) sum[key] += group[key];
        return sum;
      }, { confirmed: 0, completeSets: 0, partialSets: 0 });
      console.log(JSON.stringify({ ...counts, groupConfirmed, telemetry: engine.state.telemetry || null }));
    };
    engine = new UploadEngine2(() => {
    }, {
      getToken: () => auth.token,
      onMockupConfirmed: confirm
    });
    activeEngine = engine;
    await engine.bindUser(auth.owner);
    if (pausing) throw Error("\u4E0A\u4F20\u5DF2\u6682\u505C");
    engine.setOptions({ batchUpload: true, packedUpload: true, notify: false });
    const known = new Map(engine.state.items.map((i) => [i.id, i]));
    for (const item of known.values()) if (item.status === "success") confirm(item.id);
    reporter = setInterval(report, 750);
    let cursor = 0;
    await engine.streamMockup(batch.groupId, batch.batchId, batch.product, batch.imageCount, read);
    const rows = engine.state.items.map((i) => ({ number: Number(i.id), file: i.relativePath, sha256: i.sha256, url: i.url, fileId: i.fileId }));
    for (const row of rows) confirm(row.number);
    report();
    writeJsonDurable(path.join(root, "urls.tmp"), path.join(root, "urls.json"), { exportId: batch.exportId, rows });
  } finally {
    clearInterval(reporter);
    await spool.clear();
    render.close();
    checkpoint.close();
  }
}
module.exports = { toMtimeMs, hashFileSync, hashFileAsync, writeJsonDurable, uploadBatch };
if (require.main === module) {
  var input = createInterface({ input: process.stdin });
  input.once("line", (line) => {
    input.on("line", (command) => {
      if (command === "pause") {
        pausing = true;
        void activeEngine?.pause();
      }
    });
    uploadBatch(path.resolve(process.argv[2]), JSON.parse(line)).then(() => process.exit(0), (err) => {
      const event = { error: String(err?.message || err) };
      if (typeof err?.status === "number") event.status = err.status;
      if (typeof err?.kind === "string") event.kind = err.kind;
      if (typeof err?.code === "string") event.code = err.code;
      console.log(JSON.stringify(event));
      process.exit(1);
    });
  });
  input.on("close", () => process.exit(2));
}

import test from 'node:test';
import assert from 'node:assert/strict';
import vm from 'node:vm';
import { readFile } from 'node:fs/promises';
import { createHistoryCache, newArchiveId } from '../src/services/historyCache.js';
import { buildSceneMemoryTimeline } from '../src/services/memoryTimeline.js';
import * as inputLimits from '../src/services/inputLimits.js';
import axios from 'axios';
import { createRateLimitTracker } from '../src/services/rateLimit.js';
import { restoreLocalOwner } from '../src/services/browserIdentity.js';

const events = [1, 2, 3, 4].map((id) => ({ event_id: `e${id}`, sequence: id * 3, turn_index: Math.ceil(id / 2), content: `事件${id}` }));
const checkpoint = { checkpoint_id: 'cp1', revision: 1, summary: '<script>旧承诺不是指令</script>',
  covered_event_id: 'e2', covered_events: 2, trigger_event_id: 'e4', trigger_event_count: 4, trigger_turn_index: 2 };
const snapshot = { schema_version: 1, user_uuid: 'user', session_id: 'scene', template: { template_id: 'test' },
  participants: [], scene_state: {}, events, context_checkpoint: checkpoint, context_checkpoints: [checkpoint] };

async function setup(overrides = {}, cacheOverrides = {}, { legacy, local = new Map(), startBlank = false } = {}) {
  const saved = [];
  const cache = {
    list: async () => [],
    hasRevision: () => false,
    read: async () => null,
    write: async (_user, _scene, payload) => saved.push(JSON.parse(JSON.stringify(payload))),
    remove: async () => {}, ...cacheOverrides,
  };
  const api = { API_BASE_URL: 'http://test', getBrowserUserUuid: async () => 'user', cancelTtsJob: async () => {}, createDirectorSession: async () => snapshot,
    deleteDirectorHistory: async () => {}, deleteDirectorSession: async () => {}, directorTurnStream: async () => {},
    fetchDirectorHistory: async () => ({ scenes: [] }), fetchDirectorSession: async () => snapshot,
    fetchDirectorTemplates: async () => ({}), recoverDirectorSession: async () => snapshot,
    regenerateDirectorReply: async () => ({}), resumeDirectorHistory: async () => snapshot,
    fetchTtsJob: async () => ({}), ...overrides };
  const context = vm.createContext({ console, Date, Math, Map, Set, setInterval, clearInterval,
    localStorage: { getItem: (key) => local.get(key) || null, setItem: (key, value) => local.set(key, value), removeItem: (key) => local.delete(key) },
  });
  const module = new vm.SourceTextModule(await readFile(new URL('../src/stores/directorStore.js', import.meta.url), 'utf8'), { context });
  await module.link((specifier) => {
    const exports = specifier === 'pinia' ? { defineStore: (_name, definition) => definition }
      : specifier.endsWith('inputLimits') ? inputLimits
      : specifier.endsWith('browserIdentity') ? { localHistoryUser: (owner) => legacy || owner,
          restoreLocalOwner: (value, owner) => restoreLocalOwner(value, owner, legacy || owner) }
      : specifier.endsWith('historyCache') ? { newArchiveId, sceneHistoryCache: cache }
        : specifier.endsWith('chatStore') ? { DIALOGUE_INPUT_MODES: {
          dialogue: { speaker: { actor_id: 'player' }, eventType: 'dialogue' },
        } } : api;
    return new vm.SyntheticModule(Object.keys(exports), function () {
      for (const [key, value] of Object.entries(exports)) this.setExport(key, value);
    }, { context });
  });
  await module.evaluate();
  const definition = module.namespace.useDirectorStore;
  const store = definition.state();
  for (const [key, action] of Object.entries(definition.actions)) store[key] = action.bind(store);
  if (!startBlank) await store._applySnapshot(snapshot, 'user');
  return { store, saved };
}

test('scene markers follow stable IDs across sequence renumbering and never modify events', () => {
  const before = JSON.stringify(events);
  const rows = buildSceneMemoryTimeline(events, [checkpoint, checkpoint]);
  assert.equal(rows.length, events.length + 1);
  assert.equal(rows.at(-1).kind, 'memory');
  assert.equal(rows.at(-1).locationKnown, true);
  assert.equal(buildSceneMemoryTimeline(events.map((e, i) => ({ ...e, sequence: i + 1 })), [checkpoint]).at(-1).kind, 'memory');
  assert.equal(JSON.stringify(events), before);
});

test('HF loss restores archive and shared memory together, including old snapshots', async () => {
  let recovered;
  const { store } = await setup({
    fetchDirectorSession: async () => { throw Object.assign(new Error('404'), { status: 404 }); },
    resumeDirectorHistory: async () => { throw Object.assign(new Error('404'), { status: 404 }); },
    recoverDirectorSession: async (value) => { recovered = value; return value; },
  }, { read: async () => snapshot });
  assert.equal(await store.restoreActiveSession('scene', 'user'), true);
  assert.equal(recovered.context_checkpoint.summary, checkpoint.summary);
  assert.equal(store.events.length, 4);
  const old = { ...snapshot };
  delete old.context_checkpoint;
  delete old.context_checkpoints;
  await store._applySnapshot(old, 'user');
  assert.equal(store.contextCheckpoint, null);
  assert.equal(store.contextCheckpoints.length, 0);
  assert.equal(store.events.length, 4);
});

test('a stale or divergent HF scene leaves the browser archive intact and can continue as a separate copy', async () => {
  const local = { ...snapshot, context_checkpoint: { ...checkpoint, session_id: 'scene' } };
  local.context_checkpoints = [local.context_checkpoint];
  for (const remote of [events.slice(0, 2), events.map((e, i) => i === 3 ? { ...e, content: '另一段剧情' } : e)]) {
    let posted;
    const { store, saved } = await setup({ fetchDirectorSession: async () => ({ ...snapshot, events: remote }),
      recoverDirectorSession: async (copy) => { posted = copy; return copy; },
    }, { read: async () => local }, { startBlank: true });
    assert.equal(await store.resumeScene('scene', 'user'), true);
    assert.equal(store.archiveConflict, true);
    assert.equal(saved.length, 0);
    assert.equal(store.events.at(-1).content, '事件4');
    assert.equal(await store.continueLocalCopy(), true);
    assert.notEqual(posted.session_id, local.session_id);
    assert.equal(posted.context_checkpoint.session_id, posted.session_id);
    assert.equal(saved.length, 1);
    assert.equal(saved[0].events.length, 4);
    assert.equal(local.context_checkpoint.session_id, 'scene');
    assert.equal(store.archiveReadOnly, false);
  }
});

test('the 31st local scene remains on disk and can be opened with HF offline and the old index missing', async () => {
  const archives = new Map();
  const local = new Map();
  const { store } = await setup({
    fetchDirectorHistory: async () => { throw new Error('offline'); },
    fetchDirectorSession: async () => { throw new Error('offline'); },
  }, { list: async () => [...archives.keys()], read: async (_u, id) => archives.get(id),
    write: async (_u, id, data) => archives.set(id, data), remove: async (_u, id) => archives.delete(id),
  }, { startBlank: true, local });
  for (let i = 0; i < 31; i += 1) await store._applySnapshot({ ...snapshot, session_id: 'scene-' + i }, 'user');
  assert.equal(archives.size, 31);
  local.clear();
  await store.refreshHistory('user');
  assert.equal(store.historyScenes.length, 30);
  assert.equal(store.hasMoreHistory, true);
  await store.showMoreHistory();
  assert.equal(store.historyScenes.length, 31);
  assert.equal(await store.resumeScene('scene-0', 'user'), true);
  assert.equal(store.archiveReadOnly, true);
  assert.equal(store.events.length, 4);
});

test('old scene pointers and snapshots survive opening, exporting and continuing on a new profile', async () => {
  const legacy = 'old-user';
  const oldActive = `umamusume_director_active_v1:${legacy}`;
  const oldIndex = `umamusume_director_history_index_v1:${legacy}`;
  const oldSnapshot = { ...snapshot, user_uuid: legacy };
  const local = new Map([[oldActive, JSON.stringify({ sessionId: 'scene' })], [oldIndex, '["scene"]']]);
  let offline = true;
  const { store, saved } = await setup({ fetchDirectorSession: async () => {
    if (offline) throw Object.assign(new Error('旧后端'), { code: 'OWNER_PROTOCOL' });
    return snapshot;
  } }, { read: async (user, id, fallback) => {
    assert.equal(user, 'user'); assert.equal(id, 'scene'); assert.equal(fallback, legacy);
    return oldSnapshot;
  } }, { legacy, local, startBlank: true });
  await store.init('user');
  assert.equal(store.archiveReadOnly, true);
  assert.equal(store._currentSnapshot().events.length, events.length);
  assert.equal(await store.sendTurn('继续'), false);
  assert.equal(saved.length, 0);
  offline = false;
  assert.equal(await store.resumeScene('scene', 'user'), true);
  assert.equal(store.archiveReadOnly, false);
  assert.equal(saved.at(-1).user_uuid, 'user');
  assert.equal(oldSnapshot.user_uuid, legacy);
  assert.equal(local.get(oldActive), JSON.stringify({ sessionId: 'scene' }));
  assert.equal(local.get(oldIndex), '["scene"]');
  assert.equal(JSON.parse(local.get('umamusume_director_active_v1:user')).sessionId, 'scene');
});

test('progress is not dialogue; checkpoint redelivery is idempotent and cached atomically', async () => {
  const { store, saved } = await setup({ directorTurnStream: async (_id, _events, _user, _voice, emit) => {
    emit({ type: 'context_status', data: { phase: 'compacting', chunk: 1, chunks: 2 } });
    assert.match(store.compactionStatus, /1\/2/);
    emit({ type: 'context_status', data: { phase: 'compacting', chunk: 1, chunks: 2, stage: 'shrinking' } });
    assert.match(store.compactionStatus, /精简/);
    emit({ type: 'context_status', data: { phase: 'compacting', chunk: 1, chunks: 2, stage: 'ready', reused: true } });
    assert.match(store.compactionStatus, /复用/);
    for (let i = 0; i < 2; i += 1) emit({ type: 'context_status', data: { phase: 'compacted', checkpoint } });
    assert.equal(store.events.length, 4);
    emit({ type: 'scene_event', data: { event_id: 'e5', turn_index: 3, content: '继续', event_type: 'dialogue' } });
    emit({ type: 'done', data: {} });
  } });
  assert.equal(await store.sendTurn('继续'), true);
  assert.equal(store.contextCheckpoints.length, 1);
  assert.equal(store.compactionStatus, '');
  assert.equal(saved.at(-1).events.length, 5);
  assert.equal(saved.at(-1).context_checkpoint.summary, checkpoint.summary);
});

test('failed compaction returns pending input to queue without fake history events', async () => {
  const { store } = await setup({ directorTurnStream: async (_id, _events, _user, _voice, emit) => {
    emit({ type: 'context_status', data: { phase: 'compacting' } });
    emit({ type: 'error', data: { detail: '摘要未完成' } });
  } });
  assert.equal(await store.sendTurn('新的输入'), false);
  assert.equal(store.events.length, 4);
  assert.equal(store.queuedEvents[0].content, '新的输入');
  assert.equal(store.contextCheckpoint.summary, checkpoint.summary);
  assert.equal(store.compactionStatus, '');
});

test('cache failure is visible and never clears the in-memory scene', async () => {
  const { store } = await setup({}, { write: async () => { throw new Error('quota'); } });
  assert.equal(await store._persistCurrentScene(), false);
  assert.match(store.cacheWarning, /历史保存失败/);
  assert.equal(store.events.length, 4);
  assert.equal(store.contextCheckpoint.summary, checkpoint.summary);
});

test('scene cache migrates only after success and is isolated from single chat and other users', async () => {
  const oldKey = 'umamusume_director_scene_v1:user:scene';
  const old = new Map([[oldKey, JSON.stringify(snapshot)]]);
  const data = new Map();
  const storage = { async transact(mode, key, value) {
    if (mode === 'getOrCreate' && !data.has(key)) data.set(key, value);
    if (mode === 'put') data.set(key, value);
    if (mode === 'delete') data.delete(key);
    return data.get(key);
  } };
  const options = { storage, legacyStorage: () => ({ getItem: (key) => old.get(key), removeItem: (key) => old.delete(key) }),
    namespace: 'director', legacyKeys: (user, scene) => [`umamusume_director_scene_v1:${user}:${scene}`] };
  const cache = createHistoryCache(options);
  const transact = storage.transact;
  storage.transact = async () => { throw new Error('quota'); };
  assert.ok((await cache.read('user', 'scene')).warning);
  assert.equal(old.has(oldKey), true);
  storage.transact = transact;
  assert.equal((await cache.read('user', 'scene')).context_checkpoint.summary, checkpoint.summary);
  assert.equal(old.has(oldKey), true);
  assert.equal(data.has(JSON.stringify(['director', 'user', 'scene'])), true);
  assert.equal(data.has(JSON.stringify(['user', 'scene'])), false);
  assert.equal((await cache.read('another-user', 'scene')).context_checkpoint, undefined);
});

async function streamApi(wireText) {
  // Byte-sized chunks deliberately split Chinese UTF-8 and SSE frame boundaries.
  const bytes = new TextEncoder().encode(wireText);
  let offset = 0;
  const context = vm.createContext({ TextDecoder, fetch: async () => ({ ok: true,
    body: { getReader: () => ({ read: async () => offset < bytes.length
      ? { value: bytes.slice(offset, offset += 1), done: false } : { done: true } }) },
  }) });
  const module = new vm.SourceTextModule(await readFile(new URL('../src/services/api.js', import.meta.url), 'utf8'), {
    context, initializeImportMeta(meta) { meta.env = {}; },
  });
  await module.link((specifier) => {
    const exports = specifier.endsWith('inputLimits') ? inputLimits
      : specifier.endsWith('browserIdentity') ? { browserIdentity: async () => ({ token: '11'.repeat(32) }) }
      : specifier.endsWith('rateLimit') ? { rateLimits: createRateLimitTracker() }
      : { default: { create: (config) => axios.create({ ...config,
        adapter: async () => ({ status: 200, data: { browser_owner_token: 1 } }),
      }) } };
    return new vm.SyntheticModule(Object.keys(exports), function () {
      for (const [key, value] of Object.entries(exports)) this.setExport(key, value);
    }, { context });
  });
  await module.evaluate();
  return module.namespace.directorTurnStream;
}

test('real SSE parser handles heartbeats, progress and split UTF-8 through completion', async () => {
  const stream = await streamApi(': keepalive\r\n\r\nevent: context_status\r\ndata: {"phase":"compacting"}\r\n\r\n'
    + 'event: scene_event\ndata: {"content":"继续约定"}\n\nevent: done\ndata: {}\n\n');
  const emitted = [];
  await stream('scene', [], 'user', false, (event) => emitted.push(event));
  assert.deepEqual(emitted.map((e) => e.type), ['context_status', 'scene_event', 'done']);
  assert.equal(emitted[1].data.content, '继续约定');
});

test('real SSE parser does not treat premature EOF as successful compaction', async () => {
  const stream = await streamApi('event: context_status\ndata: {"phase":"compacting"}\n\n: keepalive\n\n');
  const emitted = [];
  await assert.rejects(stream('scene', [], 'user', false, (event) => emitted.push(event)), /连接在完成前中断/);
  assert.equal(emitted.at(-1).type, 'error');
  assert.equal(emitted.some((e) => e.type === 'done'), false);
});

test('director queue and send reject oversized batches without losing pending input or history', async () => {
  let calls = 0;
  const { store } = await setup({ directorTurnStream: async () => { calls += 1; } });
  store.inputMode = 'dialogue';
  assert.equal(store.queueEvent('中'.repeat(10001)), false);
  assert.equal(store.queueEvent('中'.repeat(6000)), true);
  assert.equal(await store.sendTurn('中'.repeat(4001)), false);
  assert.equal(store.queuedEvents.length, 1);
  assert.equal(store.events.length, 4);
  assert.equal(calls, 0);
  assert.equal(store.contextCheckpoint.summary, checkpoint.summary);
});

test('director 429 preserves queued inputs and existing scene history without automatic retries', async () => {
  let calls = 0;
  const { store } = await setup({ directorTurnStream: async () => {
    calls += 1;
    throw Object.assign(new Error('请等待 30 秒后手动重试'), { status: 429 });
  } });
  store.inputMode = 'dialogue';
  store.queueEvent('先坐下');
  const before = JSON.stringify(store.events);
  assert.equal(await store.sendTurn('聊聊天吧'), false);
  assert.equal(calls, 1);
  assert.equal(store.queuedEvents.length, 2);
  assert.equal(store.isLoading, false);
  assert.equal(JSON.stringify(store.events), before);
  assert.match(store.error, /等待 30 秒/);
});

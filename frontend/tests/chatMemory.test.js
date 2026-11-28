// Exercise the real store actions without DOM/HTTP or calling a paid model.
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import vm from 'node:vm';
import * as inputLimits from '../src/services/inputLimits.js';
import { createRateLimitTracker } from '../src/services/rateLimit.js';
import { restoreLocalOwner } from '../src/services/browserIdentity.js';

const records = [
  { role: 'user', content: '明天一起训练' },
  { role: 'assistant', content: '约好了', action: '点头', dialogue: '约好了',
    model_content: '{ "action": "点头", "dialogue": "约好了" }' },
];
const checkpoint = { revision: 1, covered_messages: 2, summary: '约定明天训练', user_uuid: 'user' };

async function setup(apiOverrides = {}, cacheOverrides = {}) {
  const rateLimits = createRateLimitTracker();
  const saved = [];
  const imports = [];
  const cache = {
    list: async () => [],
    hasRevision: () => false,
    read: async () => ({ messages: [], savedAt: '' }),
    write: async (_user, _character, payload) => saved.push(JSON.parse(JSON.stringify(payload))),
    remove: async () => {},
    ...cacheOverrides,
  };
  const api = {
    API_BASE_URL: 'http://test', getBrowserUserUuid: async () => 'user', fetchCharacters: async () => ({}), fetchCapabilities: async () => ({}),
    loadCharacter: async () => ({}), chatOnce: async () => ({}), chatStream: async () => {},
    fetchHistory: async () => ({ messages: [] }), clearHistory: async () => ({}), fetchTtsJob: async () => ({}),
    fetchDialogueContext: async () => ({ context_checkpoint: checkpoint }),
    importHistory: async (...args) => { imports.push(args); return { context_checkpoint: args[4], context_checkpoints: args[5] }; },
    ...apiOverrides,
  };
  const context = vm.createContext({ console, Date, Math, Map, Set, URL, setInterval, clearInterval,
    localStorage: { getItem: () => null, setItem: () => {} },
  });
  const module = new vm.SourceTextModule(await readFile(new URL('../src/stores/chatStore.js', import.meta.url), 'utf8'), {
    context, initializeImportMeta: (meta) => { meta.env = {}; },
  });
  await module.link((specifier) => {
    const exports = specifier === 'pinia' ? { defineStore: (_name, options) => options }
      : specifier.endsWith('inputLimits') ? inputLimits
      : specifier.endsWith('rateLimit') ? { rateLimits }
      : specifier.endsWith('browserIdentity') ? { localHistoryUser: (owner) => owner, restoreLocalOwner }
      : specifier.endsWith('historyCache') ? { dialogueHistoryCache: cache } : api;
    return new vm.SyntheticModule(Object.keys(exports), function () {
      for (const [key, value] of Object.entries(exports)) this.setExport(key, value);
    }, { context });
  });
  await module.evaluate();
  const definition = module.namespace.useChatStore;
  const store = definition.state();
  for (const [key, action] of Object.entries(definition.actions)) store[key] = action.bind(store);
  Object.assign(store, { userUuid: 'user', selectedCharacter: '米浴', sessionId: 'session', capabilities: { dialogue_memory: 1 } });
  return { store, saved, imports, rateLimits };
}

test('JSON and Markdown exports/imports round-trip memory and verbatim model replies', async () => {
  const { store, imports } = await setup();
  await store.importConversationMessages(records, 'test', checkpoint);
  assert.equal(imports[0][4], checkpoint);
  const json = store.buildConversationJson();
  assert.equal(JSON.parse(json).context_checkpoint.summary, checkpoint.summary);
  assert.equal(JSON.parse(json).messages[1].modelContent, records[1].model_content);
  for (const contents of [json, store.buildConversationMarkdown()]) {
    const target = await setup();
    await target.store.importConversationFile({ name: 'history', text: async () => contents });
    assert.equal(target.imports[0][4].summary, checkpoint.summary);
    assert.equal(target.store.messages[1].modelContent, records[1].model_content);
  }
});

test('HF empty history restores browser archive plus memory automatically', async () => {
  const { store, imports } = await setup({}, { read: async () => ({ messages: records, context_checkpoint: checkpoint }) });
  await store.refreshHistory();
  assert.equal(imports.length, 1);
  assert.equal(imports[0][3], 'browser_recovery');
  assert.equal(imports[0][4], checkpoint);
  assert.equal(store.messages.length, 2);
  assert.equal(store.contextCheckpoint.summary, checkpoint.summary);
});

test('cached characters and their complete exports are available while HF is waking up', async () => {
  let release, fetching;
  const waiting = new Promise((resolve) => { fetching = resolve; });
  const { store, saved } = await setup({
    fetchCharacters: async () => { throw new Error('offline'); },
    loadCharacter: () => new Promise((_resolve, reject) => { release = reject; fetching(); }),
  }, { list: async () => ['米浴'], read: async () => ({ messages: records, context_checkpoint: checkpoint }) });
  await store.initCharacters();
  assert.deepEqual([...store.characters], ['米浴']);
  const selection = store.selectCharacter('米浴');
  await waiting;
  assert.equal(JSON.parse(store.buildConversationJson()).messages.length, 2);
  assert.equal(store.isSelecting, true);
  release(Object.assign(new Error('HF 休眠'), { status: 503 }));
  await selection;
  assert.equal(store.contextCheckpoint.summary, checkpoint.summary);
  assert.equal(store.historyReadOnly, true);
  assert.equal(saved.length, 0);
});

test('a shorter server prefix uploads the local continuation, while different branches preserve the archive', async () => {
  const local = { read: async () => ({ messages: records, context_checkpoint: checkpoint }) };
  const newer = await setup({ fetchHistory: async () => ({ messages: records.slice(0, 1) }) }, local);
  await newer.store.refreshHistory();
  assert.equal(newer.imports[0][3], 'browser_recovery');
  assert.equal(newer.store.historyReadOnly, false);
  for (const prefix of [[], [{ role: 'user', content: '另一种剧情' }]]) {
    const { store, saved } = await setup({ loadCharacter: async () => ({ session_id: 'new-session' }),
      fetchHistory: async () => ({ messages: prefix }), importHistory: async () => {
        throw Object.assign(new Error('另一页的更新'), { status: 409 });
      } }, local);
    await store.selectCharacter('米浴');
    assert.equal(store.historyReadOnly, true);
    assert.equal(await store.sendMessage('继续'), false);
    assert.equal(store.messages[1].dialogue, '约好了');
    assert.equal(store.contextCheckpoint.summary, checkpoint.summary);
    assert.equal(saved.length, 0);
  }
});

test('new server turns extend the cached prefix without replacing its original JSON or timestamp', async () => {
  const timestamp = '2020-01-01T00:00:00.000Z';
  const extended = [...records.map(({ model_content, ...rest }) => rest), { role: 'user', content: '出发吧' }];
  const { store, imports } = await setup({ fetchHistory: async () => ({ messages: extended }) }, {
    read: async () => ({ messages: records.map((r) => ({ ...r, timestamp })), context_checkpoint: checkpoint }),
  });
  await store.refreshHistory();
  assert.equal(imports.length, 0);
  assert.equal(store.historyReadOnly, false);
  assert.equal(store.messages.length, 3);
  assert.equal(store.messages[1].createdAt, timestamp);
  assert.equal(store.messages[1].modelContent, records[1].model_content);
});

test('an old exported archive restores its own checkpoints on a different browser', async () => {
  const old = { ...checkpoint, user_uuid: 'past-browser' };
  for (const wrap of [(json) => json, (json) => '## JSON\n```json\n' + json + '\n```']) {
    const { store, imports } = await setup();
    const text = wrap(JSON.stringify({ user_uuid: old.user_uuid, messages: records,
      context_checkpoint: old, context_checkpoints: [old] }));
    assert.equal(await store.importConversationFile({ name: 'archive', text: async () => text }), true);
    assert.equal(imports[0][4].user_uuid, store.userUuid);
    assert.equal(imports[0][5][0].user_uuid, store.userUuid);
    assert.equal(store.messages[1].modelContent, records[1].model_content);
  }
});

test('an older backend still permits local viewing and export without importing anything', async () => {
  const { store, imports, saved } = await setup({ loadCharacter: async () => {
    throw Object.assign(new Error('旧后端'), { code: 'OWNER_PROTOCOL' });
  } }, { read: async () => ({ messages: records, context_checkpoint: checkpoint }) });
  await store.selectCharacter('米浴');
  assert.equal(store.sessionId, '');
  assert.equal(store.messages.length, 2);
  assert.equal(JSON.parse(store.buildConversationJson()).context_checkpoint.summary, checkpoint.summary);
  assert.equal(imports.length, 0);
  assert.equal(saved.length, 0);
});

test('memory progress does not become dialogue and completion caches the checkpoint', async () => {
  const { store, saved } = await setup({ chatStream: async (_session, _text, _voice, emit) => {
    emit({ type: 'context_status', data: { phase: 'compacting', chunk: 1, chunks: 2 } });
    assert.match(store.compactionStatus, /1\/2/);
    emit({ type: 'context_status', data: { phase: 'compacted', checkpoint } });
    emit({ type: 'structured_reply', data: { message: records[1] } });
    emit({ type: 'done' });
  } });
  await store.sendMessage('你好');
  assert.equal(store.messages.length, 2);
  assert.equal(store.messages[1].dialogue, '约好了');
  assert.equal(store.compactionStatus, '');
  assert.equal(store.isLoading, false);
  assert.equal(saved.at(-1).context_checkpoint.summary, checkpoint.summary);
});

test('failed browser persistence is visible and does not delete the conversation', async () => {
  const { store } = await setup({}, { write: async () => { throw new Error('quota exceeded'); } });
  await store.importConversationMessages(records, 'test', checkpoint);
  await store._cacheCurrentConversation();
  assert.match(store.cacheWarning, /未保存/);
  assert.equal(store.messages.length, 2);
});

test('backend rejection of stale memory clears the browser checkpoint on import', async () => {
  const { store } = await setup({ importHistory: async () => ({ context_checkpoint: null }) });
  await store.importConversationMessages(records, 'test', checkpoint);
  assert.equal(store.contextCheckpoint, null);
  assert.equal(store.messages.length, 2);
});

test('clearing history does not auto-resurrect a cache whose deletion failed', async () => {
  const { store, imports } = await setup({}, {
    read: async () => ({ messages: records, context_checkpoint: checkpoint }),
    remove: async () => { throw new Error('denied'); },
  });
  await store.clearCurrentCharacterHistory();
  assert.equal(imports.length, 0);
  assert.equal(store.messages.length, 0);
});

test('disabled browser storage does not block server history loading', async () => {
  const { store } = await setup({ fetchHistory: async () => ({ messages: records }) }, {
    read: async () => { throw new Error('denied'); },
    write: async () => { throw new Error('denied'); },
  });
  await store.refreshHistory();
  assert.equal(store.messages.length, 2);
  assert.ok(store.cacheWarning);
});

test('Markdown memory containing inline fences still imports from the authoritative JSON block', async () => {
  const source = await setup();
  const memory = { ...checkpoint, summary: '约定保留符号 ```json 和其他原话' };
  await source.store.importConversationMessages(records, 'test', memory);
  const target = await setup();
  await target.store.importConversationFile({ name: 'history.md', text: async () => source.store.buildConversationMarkdown() });
  assert.equal(target.imports[0][4].summary, memory.summary);
});

test('failed compaction restores the unaccepted draft instead of caching it as history', async () => {
  const { store, saved } = await setup({
    fetchDialogueContext: async () => ({ context_checkpoint: null, history_size: 2, busy: false }),
    chatStream: async (_session, _text, _voice, emit) => emit({ type: 'error', data: '历史压缩未完成' }),
  });
  await store.importConversationMessages(records);
  await store.sendMessage('不能丢的本次输入');
  assert.equal(store.messages.length, 2);
  assert.equal(store.failedDraft, '不能丢的本次输入');
  assert.equal(saved.at(-1).messages.length, 2);
  assert.equal(store.isLoading, false);
});

test('multiple compression snapshots survive cache and JSON/Markdown round trips without becoming messages', async () => {
  const first = { ...checkpoint, checkpoint_id: 'one', trigger_message_count: 2 };
  const second = { ...checkpoint, checkpoint_id: 'two', revision: 2, trigger_message_count: 4, summary: '第二次整理' };
  const source = await setup();
  await source.store.importConversationMessages([...records, ...records], 'test', second, [first, second]);
  await source.store._cacheCurrentConversation();
  assert.equal(source.saved.at(-1).context_checkpoints.length, 2);
  assert.equal(source.saved.at(-1).messages.length, 4);
  for (const text of [source.store.buildConversationJson(), source.store.buildConversationMarkdown()]) {
    const target = await setup();
    await target.store.importConversationFile({ name: 'history', text: async () => text });
    assert.equal(target.store.contextCheckpoints.length, 2);
    assert.equal(target.store.contextCheckpoints[0].trigger_message_count, 2);
    assert.equal(target.store.contextCheckpoints[1].trigger_message_count, 4);
    assert.equal(target.store.messages.length, 4);
    assert.equal(target.imports[0][5].length, 2);
  }
});

test('SSE checkpoint redelivery is idempotent and keeps earlier summaries', async () => {
  const { store } = await setup();
  const first = { ...checkpoint, checkpoint_id: 'one' };
  const second = { ...checkpoint, checkpoint_id: 'two', revision: 2 };
  store._rememberCheckpoint(first);
  store._rememberCheckpoint(second);
  store._rememberCheckpoint(second);
  assert.equal(store.contextCheckpoints.length, 2);
  assert.equal(store.contextCheckpoint.checkpoint_id, 'two');
  store._applyMemorySnapshot({ context_checkpoint: null, context_checkpoints: [] });
  assert.equal(store.contextCheckpoints.length, 0);
});

test('oversized send, queue and edit never remove prior messages or make an API call', async () => {
  let sends = 0;
  const { store, imports } = await setup({ chatStream: async () => { sends += 1; } });
  await store.importConversationMessages(records, 'test', checkpoint);
  const before = JSON.stringify(store.messages);
  const calls = imports.length;
  store.dialogueEventsEnabled = true;
  store.contextEventBatchEnabled = true;
  assert.equal(store.queueMessage('x'.repeat(10001)), false);
  await store.sendMessage('x'.repeat(10001));
  assert.equal(await store.regenerateFromLastUser('x'.repeat(10001)), false);
  assert.equal(sends, 0);
  assert.equal(imports.length, calls);
  assert.equal(JSON.stringify(store.messages), before);
  assert.equal(store.contextCheckpoint.summary, checkpoint.summary);
  assert.equal(store.queueMessage('x'.repeat(6000)), true);
  await store.sendMessage('x'.repeat(4001));
  assert.equal(store.queuedEvents.length, 1);
  assert.equal(store.failedDraft.length, 4001);
  assert.equal(sends, 0);
});

test('oversized files are rejected before reading; rejected history does not overwrite cache', async () => {
  const { store, saved, imports } = await setup();
  await store.importConversationMessages(records, 'test', checkpoint);
  await store._cacheCurrentConversation();
  const before = JSON.stringify(store.messages);
  const beforeSaved = JSON.stringify(saved.at(-1));
  let read = false;
  assert.equal(await store.importConversationFile({ size: inputLimits.MAX_HISTORY_BYTES + 1,
    text: async () => { read = true; return '{}'; } }), false);
  assert.equal(read, false);
  const calls = imports.length;
  assert.equal(await store.importConversationMessages([{ role: 'user', content: 'x'.repeat(200001) }]), false);
  assert.equal(JSON.stringify(store.messages), before);
  assert.equal(JSON.stringify(saved.at(-1)), beforeSaved);
  assert.equal(imports.length, calls);
  assert.equal(store.contextCheckpoint.summary, checkpoint.summary);
});

test('backend validation or rate-limit rejection preserves displayed history and summary', async () => {
  for (const status of [400, 413, 422, 429]) {
    let fail = false;
    const { store, saved } = await setup({ importHistory: async () => {
      if (fail) throw Object.assign(new Error('历史超限'), { status });
      return { context_checkpoint: checkpoint };
    } });
    await store.importConversationMessages(records, 'test', checkpoint);
    await store._cacheCurrentConversation();
    const before = JSON.stringify(store.messages);
    const beforeSaved = JSON.stringify(saved.at(-1));
    fail = true;
    assert.equal(await store.importConversationMessages([{ role: 'user', content: '替换记录' }]), false);
    assert.equal(JSON.stringify(store.messages), before);
    assert.equal(JSON.stringify(saved.at(-1)), beforeSaved);
    assert.equal(store.contextCheckpoint.summary, checkpoint.summary);
  }
});

test('regeneration locks history sync and generation against duplicate regenerate/send', async () => {
  const { store } = await setup();
  await store.importConversationMessages(records, 'test', checkpoint);
  let releaseImport, releaseReply;
  let notifyReplyStarted;
  const replyStarted = new Promise((resolve) => { notifyReplyStarted = resolve; });
  let imports = 0, replies = 0;
  store._replaceCurrentSessionHistory = () => { imports += 1; return new Promise((resolve) => { releaseImport = resolve; }); };
  store._sendMessage = () => { replies += 1; notifyReplyStarted(); return new Promise((resolve) => { releaseReply = resolve; }); };
  const first = store.regenerateFromLastUser();
  assert.equal(store.isLoading, true);
  assert.equal(await store.regenerateFromLastUser(), false);
  assert.equal(await store.sendMessage('不要重复发送'), false);
  assert.equal(imports, 1);
  releaseImport();
  await replyStarted;
  assert.equal(replies, 1);
  assert.equal(store.isLoading, true);
  assert.equal(await store.regenerateFromLastUser(), false);
  releaseReply();
  assert.equal(await first, true);
  assert.equal(store.isLoading, false);
});

test('failed regeneration history sync releases lock and preserves previous reply', async () => {
  const { store } = await setup();
  await store.importConversationMessages(records, 'test', checkpoint);
  const before = JSON.stringify(store.messages);
  let sends = 0;
  store._replaceCurrentSessionHistory = async () => { throw Object.assign(new Error('请等待 30 秒'), { status: 429 }); };
  store._sendMessage = async () => { sends += 1; };
  assert.equal(await store.regenerateFromLastUser(), false);
  assert.equal(store.isLoading, false);
  assert.equal(sends, 0);
  assert.equal(JSON.stringify(store.messages), before);
});

test('known chat cooldown prevents regeneration from truncating the last reply', async () => {
  const { store, rateLimits, imports } = await setup();
  await store.importConversationMessages(records, 'test', checkpoint);
  const before = JSON.stringify(store.messages);
  const count = imports.length;
  rateLimits.record('/chat_stream', '30');
  assert.equal(await store.regenerateFromLastUser('修改后的发言'), false);
  assert.equal(store.isLoading, false);
  assert.equal(imports.length, count);
  assert.equal(store.failedDraft, '修改后的发言');
  assert.equal(JSON.stringify(store.messages), before);
});

test('ordinary sends also reject concurrent submissions and release the lock after failure', async () => {
  const { store } = await setup();
  let calls = 0, reject;
  store._sendMessage = () => { calls += 1; return new Promise((_resolve, fail) => { reject = fail; }); };
  const first = store.sendMessage('第一句');
  assert.equal(await store.sendMessage('重复的请求'), false);
  assert.equal(await store.regenerateFromLastUser(), false);
  assert.equal(calls, 1);
  reject(new Error('generation failed'));
  await assert.rejects(first, /generation failed/);
  assert.equal(store.isLoading, false);
});

test('429 in stream or non-stream preserves draft/queued events without a recovery request', async () => {
  for (const streamMode of [true, false]) {
    const reject = async () => { throw Object.assign(new Error('请等待 30 秒'), { status: 429 }); };
    const { store } = await setup({ chatStream: reject, chatOnce: reject });
    await store.importConversationMessages(records, 'test', checkpoint);
    store.streamMode = streamMode;
    store.dialogueEventsEnabled = true;
    store.contextEventBatchEnabled = true;
    store.queueMessage('晚上了');
    const queued = JSON.stringify(store.queuedEvents);
    const before = JSON.stringify(store.messages);
    let syncs = 0;
    store._syncContextCheckpoint = async () => { syncs += 1; };
    await store.sendMessage('晚安');
    assert.equal(store.failedDraft, '晚安');
    assert.equal(JSON.stringify(store.messages), before);
    assert.equal(JSON.stringify(store.queuedEvents), queued);
    assert.equal(syncs, 0);
    assert.equal(store.isLoading, false);
  }
});

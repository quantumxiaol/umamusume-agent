import test from 'node:test';
import assert from 'node:assert/strict';
import { createHistoryCache } from '../src/services/historyCache.js';

const fixture = () => {
  const old = new Map();
  const data = new Map();
  const revisions = new Map();
  const legacy = { get length() { return old.size; }, key: (index) => [...old.keys()][index],
    getItem: (k) => old.get(k), removeItem: (k) => old.delete(k) };
  const storage = { async transact(mode, key, value, { observe, expected, revision } = {}) {
    if (mode === 'keys') return [...data.keys()].filter((entry) => entry.startsWith(key));
    if (observe) observe(revisions.get(key));
    if (mode === 'put' && revision && revisions.get(key) !== expected) {
      throw Object.assign(new Error('changed'), { code: 'LOCAL_HISTORY_CHANGED' });
    }
    if (revision) revisions.set(key, revision);
    if (mode === 'getOrCreate' && !data.has(key)) data.set(key, value);
    if (mode === 'put') data.set(key, value);
    if (mode === 'delete') data.delete(key);
    return data.get(key);
  } };
  return { old, data, storage, cache: createHistoryCache({ storage, legacyStorage: () => legacy }) };
};

test('copies legacy caches to IndexedDB and keeps the originals for older clients', async () => {
  const { old, cache, data } = fixture();
  old.set('umamusume_history_cache_v2:user:%E7%B1%B3%E6%B5%B4', JSON.stringify({ messages: [{ content: '旧历史' }] }));
  assert.equal((await cache.read('user', '米浴')).messages[0].content, '旧历史');
  assert.equal(old.size, 1);
  assert.equal(data.size, 1);
  assert.equal(data.has(JSON.stringify(['user', '米浴'])), true);
});

test('a stale tab can neither overwrite a newer local conversation nor resurrect a deleted archive', async () => {
  const { cache, storage } = fixture();
  const tab = createHistoryCache({ storage, legacyStorage: () => ({ getItem: () => null }) });
  await cache.write('owner', 'character', { messages: ['first'] });
  await tab.read('owner', 'character');
  await cache.write('owner', 'character', { messages: ['first', 'second'] });
  await tab.read('owner', 'character', 'owner', { trackWrites: false });
  await assert.rejects(tab.write('owner', 'character', { messages: ['stale'] }), { code: 'LOCAL_HISTORY_CHANGED' });
  assert.deepEqual((await tab.read('owner', 'character')).messages, ['first', 'second']);
  await cache.remove('owner', 'character');
  await assert.rejects(tab.write('owner', 'character', { messages: ['stale'] }), { code: 'LOCAL_HISTORY_CHANGED' });
  assert.equal((await tab.read('owner', 'character')).messages.length, 0);
});

test('an explicit deletion masks a legacy copy if browser cleanup was interrupted', async () => {
  const { cache, old } = fixture();
  await cache.write('new', 'name', { messages: ['完整进度'] });
  await cache.remove('new', 'name');
  old.set('umamusume_history_cache_v1:legacy:name', JSON.stringify({ messages: ['更早的版本'] }));
  assert.deepEqual((await cache.read('new', 'name', 'legacy')).messages, []);
  assert.deepEqual((await cache.read('new', 'name', 'legacy', { originalOnly: true })).messages, ['更早的版本']);
});

test('offline character listing reads only keys for this profile and its legacy archives', async () => {
  const { old, cache, data } = fixture();
  await cache.write('new', '米浴', { messages: [] });
  await cache.write('legacy', '米浴', { messages: [] });
  await cache.write('another', 'other', { messages: [] });
  data.set(JSON.stringify(['director', 'new', 'scene']), {});
  data.set(JSON.stringify(['umamusume-browser-credential-v1', 'url']), {});
  old.set('umamusume_history_cache_v1:legacy:' + encodeURIComponent('爱慕织姬'), '{}');
  old.set('umamusume_history_cache_v2:newer:other', '{}');
  assert.deepEqual(await cache.list('new', 'legacy'), ['米浴', '爱慕织姬']);
});

test('failed migration retains the original cache and returns a visible warning', async () => {
  const { old, cache, storage } = fixture();
  old.set('umamusume_history_cache_v1:user:character', JSON.stringify({ messages: [{ content: '不能丢' }] }));
  storage.transact = async () => { throw new Error('quota'); };
  const saved = await cache.read('user', 'character');
  assert.equal(saved.messages[0].content, '不能丢');
  assert.ok(saved.warning);
  assert.equal(old.size, 1);
  await assert.rejects(cache.write('user', 'character', { messages: [] }), /quota/);
});

test('queued writes snapshot transcript and memory together, then delete in order', async () => {
  const { cache } = fixture();
  const first = { messages: ['one'], context_checkpoint: { revision: 1 } };
  const written = cache.write('u', 'c', first);
  first.messages.push('later mutation');
  first.context_checkpoint.revision = 99;
  await written;
  assert.deepEqual(await cache.read('u', 'c'), { messages: ['one'], context_checkpoint: { revision: 1 } });
  const writes = [cache.write('u', 'c', { messages: ['two'] }), cache.write('u', 'c', { messages: ['three'] }), cache.remove('u', 'c')];
  await Promise.all(writes);
  assert.deepEqual((await cache.read('u', 'c')).messages, []);
});

test('a failed write does not poison later saves or another browser/character key', async () => {
  const { cache, storage } = fixture();
  const transact = storage.transact;
  storage.transact = async () => { throw new Error('temporary failure'); };
  await assert.rejects(cache.write('a', 'c', { messages: ['lost'] }));
  storage.transact = transact;
  await cache.write('a', 'c', { messages: ['a'] });
  await cache.write('b', 'c', { messages: ['b'] });
  await cache.write('a', 'd', { messages: ['d'] });
  assert.deepEqual((await cache.read('a', 'c')).messages, ['a']);
  assert.deepEqual((await cache.read('b', 'c')).messages, ['b']);
  assert.deepEqual((await cache.read('a', 'd')).messages, ['d']);
});

test('credential upgrade reads old storage in place and saves newer turns only in the new profile', async () => {
  const { old, data, cache } = fixture();
  const original = { messages: [{ content: '旧存档' }], context_checkpoint: { summary: '旧承诺' } };
  const text = JSON.stringify(original);
  const key = 'umamusume_history_cache_v1:legacy:one';
  old.set(key, text);
  data.set(JSON.stringify(['legacy', 'two']), original);
  for (const name of ['one', 'two']) {
    assert.equal((await cache.read('new', name, 'legacy')).messages[0].content, '旧存档');
    await cache.write('new', name, { messages: ['续写'] });
    assert.deepEqual((await cache.read('new', name, 'legacy')).messages, ['续写']);
    assert.equal((await cache.read('new', name, 'legacy', { originalOnly: true })).messages[0].content, '旧存档');
  }
  assert.equal(old.get(key), text);
  assert.deepEqual(data.get(JSON.stringify(['legacy', 'two'])), original);
  assert.equal(data.has(JSON.stringify(['legacy', 'one'])), false);
});

import test from 'node:test';
import assert from 'node:assert/strict';
import vm from 'node:vm';
import { readFile } from 'node:fs/promises';
import { webcrypto } from 'node:crypto';

async function tab(localStorage, locks, crypto = webcrypto, indexedHistoryStorage = {}) {
  const context = vm.createContext({ localStorage, navigator: { locks }, crypto });
  const source = await readFile(new URL('../src/services/browserIdentity.js', import.meta.url), 'utf8');
  const module = new vm.SourceTextModule(source, { context });
  await module.link(() => new vm.SyntheticModule(['indexedHistoryStorage'], function () {
    this.setExport('indexedHistoryStorage', indexedHistoryStorage);
  }, { context }));
  await module.evaluate();
  return module.namespace;
}

test('concurrent tabs keep one private credential and recover local records under the new owner', async () => {
  const legacy = '00000000-0000-4000-8000-000000000001';
  const data = new Map([['umamusume_user_uuid', legacy]]);
  const storage = { getItem: (key) => data.get(key), setItem: (key, value) => data.set(key, value),
    removeItem: (key) => data.delete(key) };
  let last = Promise.resolve();
  const locks = { request: (_key, fn) => { last = last.then(fn); return last; } };
  const first = await tab(storage, locks, { subtle: webcrypto.subtle, getRandomValues: (bytes) => bytes.fill(0x11) });
  const second = await tab(storage, locks);
  const [a, b] = await Promise.all([first.browserIdentity('https://a.test'), second.browserIdentity('https://a.test')]);
  assert.equal(a.token, '11'.repeat(32));
  assert.equal(a.userUuid, '02d449a3-1fbb-867c-8f35-2e9968a79e3e'); // Same wire vector as the Python client fixtures.
  assert.equal(a.token, b.token);
  assert.equal(storage.getItem('umamusume_user_uuid'), legacy);
  assert.equal(second.localHistoryUser(b.userUuid), legacy);
  const backup = { user_uuid: legacy, context_checkpoint: { user_uuid: legacy, summary: '旧记忆' },
    context_checkpoints: [{ user_uuid: 'someone-else' }] };
  const recovered = second.restoreLocalOwner(backup, b.userUuid);
  assert.equal(recovered.user_uuid, b.userUuid);
  assert.equal(recovered.context_checkpoint.user_uuid, b.userUuid);
  assert.equal(recovered.context_checkpoint.summary, '旧记忆');
  assert.equal(recovered.context_checkpoints[0].user_uuid, 'someone-else');
  assert.equal(backup.user_uuid, legacy);
  assert.ok(!JSON.stringify(recovered).includes(a.token));
  const otherServer = await second.browserIdentity('https://b.test');
  assert.notEqual(otherServer.token, b.token);
  assert.equal(second.localHistoryUser(otherServer.userUuid), otherServer.userUuid);
  assert.equal(storage.getItem('umamusume_user_uuid'), legacy);
});

test('without Web Locks an existing credential restores the older UUID key and stays bound to one backend', async () => {
  const legacy = '00000000-0000-4000-8000-000000000001';
  const key = JSON.stringify(['umamusume-browser-credential-v1', 'https://first.test']);
  const data = new Map([[key, JSON.stringify({ token: '11'.repeat(32), legacyUuid: legacy })]]);
  const idb = new Map();
  const local = { getItem: (name) => data.get(name), setItem: (name, value) => data.set(name, value) };
  const storage = { transact: async (mode, name, value) => {
    assert.equal(mode, 'getOrCreate');
    if (!idb.has(name)) idb.set(name, value);
    return idb.get(name);
  } };
  const first = await tab(local, null, webcrypto, storage);
  const second = await tab(local, null, webcrypto, storage);
  const a = await first.browserIdentity('https://first.test');
  assert.equal(local.getItem('umamusume_user_uuid'), legacy);
  const [b, c] = await Promise.all([first.browserIdentity('https://second.test'), second.browserIdentity('https://second.test')]);
  assert.equal(b.token, c.token);
  assert.equal(first.localHistoryUser(a.userUuid), legacy);
  assert.equal(second.localHistoryUser(c.userUuid), c.userUuid);
});

test('a full old localStorage can keep every record and recover the same private identity after reload', async () => {
  const legacy = '00000000-0000-4000-8000-000000000001';
  const local = { getItem: (name) => name === 'umamusume_user_uuid' ? legacy : null,
    setItem: () => { throw new Error('quota exceeded'); } };
  const committed = new Map();
  const storage = { transact: async (_mode, key, proposed) => {
    if (!committed.has(key)) committed.set(key, proposed);
    return committed.get(key);
  } };
  const locks = { request: (_key, fn) => fn() };
  const first = await tab(local, locks, webcrypto, storage);
  const later = await tab(local, locks, webcrypto, storage);
  const id = await first.browserIdentity('https://space.test');
  assert.equal((await later.browserIdentity('https://space.test')).token, id.token);
  assert.equal(later.localHistoryUser(id.userUuid), legacy);
});

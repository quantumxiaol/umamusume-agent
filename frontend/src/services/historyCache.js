// One atomic record contains the full transcript and its matching checkpoint.
// No audio bytes or playback URLs belong in this store.
export const newArchiveId = () => Array.from(crypto.getRandomValues(new Uint8Array(16)),
  (byte) => byte.toString(16).padStart(2, '0')).join('');

export const indexedHistoryStorage = {
  async transact(mode, key, value, { observe, expected, revision } = {}) {
    const db = await new Promise((resolve, reject) => {
      const request = indexedDB.open('umamusume-dialogue-history', 1);
      let blocked = false;
      request.onupgradeneeded = () => request.result.createObjectStore('histories');
      request.onsuccess = () => {
        if (blocked) request.result.close();
        else resolve(request.result);
      };
      request.onerror = () => reject(request.error);
      request.onblocked = () => {
        blocked = true;
        reject(new Error('历史数据库被旧页面占用，请关闭其他标签页后重试。'));
      };
    });
    try {
      return await new Promise((resolve, reject) => {
        const tx = db.transaction('histories', ['get', 'keys'].includes(mode) ? 'readonly' : 'readwrite');
        const store = tx.objectStore('histories');
        if (mode === 'keys') {
          const keys = store.getAllKeys(IDBKeyRange.bound(key, key + '\uffff'));
          tx.oncomplete = () => resolve(keys.result);
          tx.onabort = tx.onerror = () => reject(tx.error);
          return;
        }
        const revisionKey = JSON.stringify(['umamusume-history-revision-v1', key]);
        const observed = observe ? store.get(revisionKey) : null;
        let request;
        if (mode === 'put' && revision) {
          // Compare a small revision in the same transaction as the archive
          // write. A slow HF response or another tab cannot roll back this key.
          request = store.get(revisionKey);
          request.onsuccess = () => {
            if (request.result !== expected) {
              reject(Object.assign(new Error('另一标签页已更新本机存档。'), { code: 'LOCAL_HISTORY_CHANGED' }));
              return;
            }
            store.put(value, key);
            store.put(revision, revisionKey);
          };
        } else if (mode === 'delete') {
          request = store.delete(key);
          if (revision) store.put(revision, revisionKey);
        } else {
          request = mode === 'put' ? store.put(value, key) : store.get(key);
        }
        if (mode === 'getOrCreate') {
          request.onsuccess = () => {
            if (request.result === undefined && !observed?.result) store.add(value, key);
          };
        }
        tx.oncomplete = () => {
          if (observed) observe(observed.result);
          resolve(mode === 'getOrCreate' && !observed?.result ? request.result ?? value : request.result);
        };
        tx.onabort = () => reject(tx.error || new Error('浏览器历史保存事务被取消。'));
        tx.onerror = () => reject(tx.error || new Error('浏览器历史保存失败。'));
      });
    } finally {
      db.close();
    }
  },
};

export const createHistoryCache = ({ storage = indexedHistoryStorage, legacyStorage = () => localStorage,
  namespace = '', legacyKeys = null } = {}) => {
  const pending = new Map();
  const revisions = new Map();
  const keyFor = (user, character) => JSON.stringify(namespace ? [namespace, user, character] : [user, character]);
  const oldKeys = legacyKeys || ((user, character) => [2, 1].map((version) => (
    `umamusume_history_cache_v${version}:${encodeURIComponent(user)}:${encodeURIComponent(character)}`
  )));
  const serial = (key, operation) => {
    const next = (pending.get(key) || Promise.resolve()).catch(() => {}).then(operation);
    pending.set(key, next);
    next.finally(() => { if (pending.get(key) === next) pending.delete(key); }).catch(() => {});
    return next;
  };
  const cleanLegacy = (user, character) => {
    for (const key of oldKeys(user, character)) legacyStorage().removeItem(key);
  };
  return {
    hasRevision(user, character) {
      return Boolean(revisions.get(keyFor(user, character)));
    },
    async list(user, fallbackUser = user) {
      const names = new Set();
      for (const source of new Set([user, fallbackUser])) {
        const ownerParts = namespace ? [namespace, source] : [source];
        const prefix = JSON.stringify(ownerParts).slice(0, -1) + ',';
        try {
          for (const key of await storage.transact('keys', prefix)) {
            const name = JSON.parse(key).at(-1);
            if (typeof name === 'string' && key === keyFor(source, name)) names.add(name);
          }
        } catch (_) { /* Old localStorage archives can still be listed. */ }
        try {
          const legacy = legacyStorage();
          const prefixes = oldKeys(source, '');
          for (let i = 0; i < legacy.length; i += 1) {
            const key = legacy.key(i);
            const match = prefixes.find((start) => key?.startsWith(start));
            if (match) names.add(decodeURIComponent(key.slice(match.length)));
          }
        } catch (_) { /* IndexedDB archives can still be listed. */ }
      }
      return [...names];
    },
    read(user, character, fallbackUser = user, { originalOnly = false, trackWrites = true } = {}) {
      const key = keyFor(user, character);
      return serial(key, async () => {
        let warning = '';
        for (const source of new Set(originalOnly ? [fallbackUser] : [user, fallbackUser])) {
          let seenRevision;
          const observe = (revision) => {
            seenRevision = revision;
            if (source === user && trackWrites && !originalOnly) revisions.set(key, revision);
          };
          try {
            const saved = await storage.transact('get', keyFor(source, character), undefined, { observe });
            if (saved) return saved;
            if (seenRevision) break; // An explicit deletion also masks older localStorage copies.
          } catch (_err) {
            warning = '无法使用大容量浏览器缓存，请导出历史备份。';
          }
          for (const legacyKey of oldKeys(source, character)) {
            const raw = legacyStorage().getItem(legacyKey);
            if (!raw) continue;
            let saved = JSON.parse(raw);
            // A credential upgrade only reads the old profile. Older clients
            // can keep using both their localStorage and IndexedDB records.
            if (source === user && !originalOnly) {
              try {
                saved = await storage.transact('getOrCreate', key, saved, { observe });
                if (!saved) return { messages: [], savedAt: '', warning };
                warning = '';
              } catch (_err) {
                warning = '旧历史缓存尚未迁移成功，已保留原缓存，请导出备份。';
              }
            }
            return { ...saved, warning };
          }
        }
        return { messages: [], savedAt: '', warning };
      });
    },
    write(user, character, payload) {
      // Snapshot Vue proxies before awaiting; later UI mutations cannot pair an
      // old transcript with a newer checkpoint in an outstanding write.
      const snapshot = JSON.parse(JSON.stringify(payload));
      const key = keyFor(user, character);
      return serial(key, async () => {
        const revision = newArchiveId();
        await storage.transact('put', key, snapshot, { expected: revisions.get(key), revision });
        revisions.set(key, revision);
      });
    },
    remove(user, character) {
      const key = keyFor(user, character);
      return serial(key, async () => {
        const revision = newArchiveId();
        await storage.transact('delete', key, undefined, { revision });
        revisions.set(key, revision);
        cleanLegacy(user, character);
      });
    },
  };
};

export const dialogueHistoryCache = createHistoryCache();
export const sceneHistoryCache = createHistoryCache({
  namespace: 'director',
  legacyKeys: (user, scene) => [`umamusume_director_scene_v1:${encodeURIComponent(user)}:${encodeURIComponent(scene)}`],
});

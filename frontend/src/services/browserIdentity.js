import { indexedHistoryStorage } from './historyCache.js';

const legacyUuidKey = 'umamusume_user_uuid';
const legacyBackendKey = 'umamusume_legacy_history_backend_v1';
const identities = new Map();
const legacyUsers = new Map();

async function storedValue(key, create, decode = JSON.parse) {
  async function loadOrCreate() {
    const cached = localStorage.getItem(key);
    if (cached) return decode(cached);
    const candidate = create();
    let value;
    try {
      value = await indexedHistoryStorage.transact('getOrCreate', key, candidate);
    } catch (error) {
      // Web Locks also serialize creation when IndexedDB is unavailable.
      if (!navigator.locks) throw error;
      localStorage.setItem(key, typeof candidate === 'string' ? candidate : JSON.stringify(candidate));
      return candidate;
    }
    try {
      localStorage.setItem(key, typeof value === 'string' ? value : JSON.stringify(value));
    } catch (_) { /* A full legacy localStorage can keep its archives. IndexedDB already committed. */ }
    return value;
  }
  return navigator.locks ? navigator.locks.request(key, loadOrCreate) : loadOrCreate();
}

async function initialize(baseUrl) {
  const key = JSON.stringify(['umamusume-browser-credential-v1', baseUrl]);
  const saved = await storedValue(key, () => {
    const bytes = crypto.getRandomValues(new Uint8Array(32));
    const token = Array.from(bytes, (byte) => byte.toString(16).padStart(2, '0')).join('');
    return { token, legacyUuid: localStorage.getItem(legacyUuidKey) };
  });
  const secret = Uint8Array.from(saved.token.match(/../g), (hex) => parseInt(hex, 16));
  const digest = new Uint8Array(await crypto.subtle.digest('SHA-256', secret)).slice(0, 16);
  digest[6] = (digest[6] & 0x0f) | 0x80;
  digest[8] = (digest[8] & 0x3f) | 0x80;
  const hex = Array.from(digest, (byte) => byte.toString(16).padStart(2, '0')).join('');
  const userUuid = [hex.slice(0, 8), hex.slice(8, 12), hex.slice(12, 16), hex.slice(16, 20), hex.slice(20)].join('-');
  if (saved.legacyUuid) {
    // Old archives had no backend tag. Only the first upgraded backend on this
    // origin may recover them, and older tabs must retain their original UUID.
    const backend = await storedValue(legacyBackendKey, () => baseUrl, (url) => url);
    if (backend === baseUrl) {
      if (!localStorage.getItem(legacyUuidKey)) {
        try { localStorage.setItem(legacyUuidKey, saved.legacyUuid); } catch (_) { /* Retry on the next open. */ }
      }
      legacyUsers.set(userUuid, saved.legacyUuid);
    }
  }
  return { token: saved.token, userUuid };
}

export function browserIdentity(baseUrl) {
  if (!identities.has(baseUrl)) {
    identities.set(baseUrl, initialize(baseUrl).catch(() => {
      identities.delete(baseUrl);
      throw new Error('无法建立浏览器身份，请使用 HTTPS 或 localhost，并允许浏览器保存站点数据。');
    }));
  }
  return identities.get(baseUrl);
}

// The legacy UUID locates backups on this device only. All HTTP requests use
// the credential-derived identity, including recovery of a local scene.
export function localHistoryUser(owner) {
  return legacyUsers.get(owner) || owner;
}

export function restoreLocalOwner(snapshot, owner, old = localHistoryUser(owner)) {
  if (!snapshot || old === owner) return snapshot;
  const rebind = (cp) => cp?.user_uuid === old ? { ...cp, user_uuid: owner } : cp;
  return {
    ...snapshot,
    ...(snapshot.user_uuid === old ? { user_uuid: owner } : {}),
    ...(snapshot.userUuid === old ? { userUuid: owner } : {}),
    context_checkpoint: rebind(snapshot.context_checkpoint),
    context_checkpoints: snapshot.context_checkpoints?.map(rebind),
  };
}

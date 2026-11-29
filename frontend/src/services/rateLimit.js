// Match the server's two existing buckets. Cooldowns are tab-local and never
// persisted; expiry permits a manual retry, never a replay of a POST request.
const CHAT_PATHS = new Set(['/chat', '/chat_stream', '/director/turn', '/director/turn_stream', '/stage/turn']);
const SERVER_LIMIT_REASONS = new Map([
  ['global_rate', '服务器当前请求量已达上限'],
  ['global_concurrency', '服务器的生成名额已满'],
]);
const bucketFor = (url) => {
  const path = new URL(url, 'http://local').pathname;
  if (path === '/' || path === '/audio') return null;
  return CHAT_PATHS.has(path) || (path.startsWith('/director/sessions/') && path.endsWith('/regenerate')) ? 'chat' : 'default';
};

export function createRateLimitTracker(now = Date.now) {
  const deadlines = new Map();
  const listeners = new Set();
  const remaining = (bucket) => Math.max(0, Math.ceil(((deadlines.get(bucket)?.retryAt || 0) - now()) / 1000));
  const makeError = (bucket) => Object.assign(
    new Error(`${deadlines.get(bucket).reason}，请等待 ${remaining(bucket)} 秒后手动重试。`),
    { code: 'RATE_LIMIT', status: 429, retryAfter: remaining(bucket), retryAt: deadlines.get(bucket).retryAt, bucket },
  );
  return {
    check(url) {
      const bucket = bucketFor(url);
      if (remaining(bucket)) throw makeError(bucket);
    },
    record(url, header, bodySeconds, limitScope) {
      let seconds;
      if (header != null && String(header).trim()) {
        seconds = Number(header);
        if (!Number.isFinite(seconds)) seconds = (Date.parse(header) - now()) / 1000;
      }
      if (!Number.isFinite(seconds) || seconds < 0) seconds = Number(bodySeconds);
      if (!Number.isFinite(seconds) || seconds < 0) seconds = 60;
      const bucket = bucketFor(url) || 'default';
      const retryAt = now() + Math.max(1, Math.ceil(seconds)) * 1000;
      if (retryAt >= (deadlines.get(bucket)?.retryAt || 0)) {
        const reason = SERVER_LIMIT_REASONS.get(limitScope) || '请求过于频繁';
        deadlines.set(bucket, { retryAt, reason });
      }
      listeners.forEach((listener) => listener());
      return makeError(bucket);
    },
    snapshot() {
      return [...deadlines.entries()].map(([bucket, { reason }]) => ({ bucket, reason, seconds: remaining(bucket) }))
        .filter((item) => item.seconds > 0);
    },
    subscribe(listener) {
      listeners.add(listener);
      return () => listeners.delete(listener);
    },
  };
}

export const rateLimits = createRateLimitTracker();

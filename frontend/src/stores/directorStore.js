import { defineStore } from 'pinia';

import {
  API_BASE_URL,
  cancelTtsJob,
  createDirectorSession,
  deleteDirectorHistory,
  deleteDirectorSession,
  directorTurnStream,
  fetchDirectorHistory,
  fetchDirectorSession,
  fetchDirectorTemplates,
  recoverDirectorSession,
  regenerateDirectorReply,
  resumeDirectorHistory,
  fetchTtsJob,
} from '@/services/api';
import { DIALOGUE_INPUT_MODES } from '@/stores/chatStore';
import { newArchiveId, sceneHistoryCache } from '@/services/historyCache';
import { localHistoryUser, restoreLocalOwner } from '@/services/browserIdentity';
import { inputBatchError } from '@/services/inputLimits';


const DIRECTOR_ACTIVE_SESSION_PREFIX = 'umamusume_director_active_v1';
const DIRECTOR_HISTORY_INDEX_PREFIX = 'umamusume_director_history_index_v1';
const DIRECTOR_DELETED_INDEX_PREFIX = 'umamusume_director_deleted_v1';
const SCENES_PER_PAGE = 30;
const TERMINAL_TTS_STATES = new Set(['ready', 'failed', 'cancelled', 'expired']);


const resolveAudioUrl = (url) => {
  if (!url) {
    return '';
  }
  if (url.startsWith('http://') || url.startsWith('https://')) {
    return url;
  }
  return url.startsWith('/') ? `${API_BASE_URL}${url}` : url;
};


const normalizeVoice = (value) => {
  const jobId = String(value?.job_id || value?.jobId || '').trim();
  if (!jobId) {
    return null;
  }
  return {
    requested: true,
    job_id: jobId,
    status: String(value?.state || value?.status || 'queued'),
    audio_url: resolveAudioUrl(value?.audio_url || ''),
    error: String(value?.error || ''),
  };
};


const eventForBrowserCache = (event) => ({
  ...event,
  ...(event.voice?.job_id ? {
    voice: {
      requested: true,
      job_id: event.voice.job_id,
      status: event.voice.status || 'queued',
    },
  } : { voice: undefined }),
});


const activeSessionKey = (userUuid) => (
  `${DIRECTOR_ACTIVE_SESSION_PREFIX}:${encodeURIComponent(userUuid || '')}`
);


const historyIndexKey = (userUuid) => (
  `${DIRECTOR_HISTORY_INDEX_PREFIX}:${encodeURIComponent(userUuid || '')}`
);


const deletedIndexKey = (userUuid) => (
  `${DIRECTOR_DELETED_INDEX_PREFIX}:${encodeURIComponent(userUuid || '')}`
);


const profileValue = (keyFor, user) => localStorage.getItem(keyFor(user)) ?? localStorage.getItem(keyFor(localHistoryUser(user)));

const readStringArray = (keyFor, user) => {
  if (typeof localStorage === 'undefined') {
    return [];
  }
  try {
    const value = JSON.parse(profileValue(keyFor, user) || '[]');
    return Array.isArray(value)
      ? value.map((item) => String(item || '')).filter(Boolean)
      : [];
  } catch (_err) {
    return [];
  }
};


const writeStringArray = (key, values) => {
  if (typeof localStorage === 'undefined') {
    return false;
  }
  try {
    localStorage.setItem(key, JSON.stringify([...new Set(values)]));
    return true;
  } catch (_err) {
    return false;
  }
};


const readSceneSnapshot = async (userUuid, sessionId, options) => {
  if (!userUuid || !sessionId) {
    return null;
  }
  try {
    const snapshot = restoreLocalOwner(await sceneHistoryCache.read(userUuid, sessionId, localHistoryUser(userUuid), options), userUuid);
    if (
      !snapshot
      || snapshot.schema_version !== 1
      || snapshot.user_uuid !== userUuid
      || snapshot.session_id !== sessionId
    ) {
      return null;
    }
    return snapshot;
  } catch (_err) {
    return null;
  }
};


const writeSceneSnapshot = async (userUuid, snapshot) => {
  const sessionId = String(snapshot?.session_id || '');
  if (!userUuid || !sessionId || typeof localStorage === 'undefined') {
    return false;
  }
  try {
    // The transcript and all memory revisions commit atomically. localStorage
    // only holds the small scene index / active ID, not megabytes of history.
    await sceneHistoryCache.write(userUuid, sessionId, snapshot);
    const indexKey = historyIndexKey(userUuid);
    const sessionIds = [sessionId, ...readStringArray(historyIndexKey, userUuid).filter((item) => item !== sessionId)];
    // The index preserves display order. The archive remains discoverable
    // through IndexedDB even when localStorage is full.
    writeStringArray(indexKey, sessionIds);
    return true;
  } catch (err) {
    if (err.code === 'LOCAL_HISTORY_CHANGED') throw err;
    return false;
  }
};


const removeSceneSnapshot = async (userUuid, sessionId) => {
  if (!userUuid || !sessionId || typeof localStorage === 'undefined') {
    return;
  }
  for (const user of new Set([userUuid, localHistoryUser(userUuid)])) {
    await sceneHistoryCache.remove(user, sessionId);
  }
  writeStringArray(
    historyIndexKey(userUuid),
    readStringArray(historyIndexKey, userUuid).filter((item) => item !== sessionId),
  );
};


const markSceneDeleted = (userUuid, sessionId) => {
  writeStringArray(
    deletedIndexKey(userUuid),
    [
      sessionId,
      ...readStringArray(deletedIndexKey, userUuid)
        .filter((item) => item !== sessionId),
    ],
  );
};


const retainsFields = (remote, saved) => {
  if (saved == null) return remote == null;
  if (Array.isArray(saved)) return Array.isArray(remote) && remote.length === saved.length
    && saved.every((item, index) => retainsFields(remote[index], item));
  if (typeof saved !== 'object') return remote === saved;
  return remote != null && Object.entries(saved).every(([key, value]) => retainsFields(remote[key], value));
};

const includesLocalScene = (remote, local) => {
  if (remote.session_id !== local.session_id
    || !retainsFields(remote.template, local.template)
    || (remote.story_outline || '') !== (local.story_outline || '')
    || !retainsFields(remote.participants, local.participants)
    || (remote.turn_index || 0) < (local.turn_index || 0)) return false;
  const events = remote.events || [];
  if (events.length === local.events.length && !retainsFields(remote.scene_state, local.scene_state)) return false;
  return (local.events || []).every((event, index) => {
    const next = events[index];
    if (!next || next.event_id !== event.event_id || next.actor?.actor_id !== event.actor?.actor_id
      || JSON.stringify(next.target_actor_ids || []) !== JSON.stringify(event.target_actor_ids || [])) return false;
    return ['turn_index', 'revision', 'event_type', 'content', 'action', 'dialogue'].every(
      (field) => (next[field] || '') === (event[field] || ''),
    ) && retainsFields(next.scene_patch, event.scene_patch);
  });
};


const snapshotSummary = (snapshot) => {
  const events = Array.isArray(snapshot?.events) ? snapshot.events : [];
  const latest = events[events.length - 1] || {};
  return {
    session_id: snapshot.session_id,
    template_id: snapshot.template?.template_id || '',
    scene_name: snapshot.template?.name || '导演场景',
    location: snapshot.scene_state?.location || '',
    time: snapshot.scene_state?.time || '',
    character_names: (snapshot.participants || [])
      .filter((item) => ['umamusume', 'npc'].includes(item?.actor?.actor_type))
      .map((item) => item.actor.display_name),
    turn_index: Number(snapshot.turn_index || 0),
    event_count: events.length,
    preview: String(latest.dialogue || latest.content || latest.action || '').slice(0, 160),
    created_at: snapshot.created_at,
    updated_at: snapshot.last_active_at || snapshot.created_at,
    is_custom: String(snapshot.template?.template_id || '').startsWith('custom_'),
    source: 'browser',
  };
};


const readActiveSession = (userUuid) => {
  if (!userUuid || typeof localStorage === 'undefined') {
    return '';
  }
  try {
    const payload = JSON.parse(profileValue(activeSessionKey, userUuid) || '{}');
    return String(payload?.sessionId || '');
  } catch (_err) {
    return '';
  }
};


const writeActiveSession = (userUuid, sessionId) => {
  if (!userUuid || !sessionId || typeof localStorage === 'undefined') {
    return;
  }
  try {
    localStorage.setItem(activeSessionKey(userUuid), JSON.stringify({ version: 1, sessionId, savedAt: new Date().toISOString() }));
  } catch (_) { /* The scene can still be opened from history if storage is full. */ }
};

export const hasLocalDirectorHistory = (userUuid) => Boolean(userUuid && (
  readActiveSession(userUuid) || readStringArray(historyIndexKey, userUuid).length
));


const clearActiveSession = (userUuid) => {
  if (!userUuid || typeof localStorage === 'undefined') {
    return;
  }
  if (localHistoryUser(userUuid) === userUuid) localStorage.removeItem(activeSessionKey(userUuid));
  else localStorage.setItem(activeSessionKey(userUuid), '{}');
};


const defaultCustomScene = () => ({
  name: '自定义场景',
  location: '',
  subLocation: '',
  time: '',
  weather: '',
  lighting: '',
  atmosphere: '',
  ambientSound: '',
  props: '',
  openingNarration: '',
});


const queuedEvent = (content, inputMode) => {
  const mode = DIALOGUE_INPUT_MODES[inputMode]
    ? inputMode
    : 'dialogue';
  const preset = DIALOGUE_INPUT_MODES[mode];
  return {
    id: `director-queued-${Date.now()}-${Math.random().toString(16).slice(2)}`,
    content: String(content || '').trim(),
    inputMode: mode,
    speaker: { ...preset.speaker },
    event_type: preset.eventType,
  };
};


export const useDirectorStore = defineStore('director', {
  state: () => ({
    templates: [],
    sceneSource: 'preset',
    selectedTemplateId: '',
    customScene: defaultCustomScene(),
    storyOutline: '',
    selectedCharacterNames: [],
    sessionId: '',
    activeTemplate: null,
    participants: [],
    sceneState: {},
    events: [],
    contextCheckpoint: null,
    contextCheckpoints: [],
    compactionStatus: '',
    turnIndex: 0,
    createdAt: '',
    lastActiveAt: '',
    inputMode: 'dialogue',
    queuedEvents: [],
    historyScenes: [],
    historyLimit: SCENES_PER_PAGE,
    hasMoreHistory: false,
    historyRequest: 0,
    currentUserUuid: '',
    isRestoring: false,
    isHistoryLoading: false,
    isLoading: false,
    regeneratingEventId: '',
    error: null,
    historyError: null,
    cacheWarning: '',
    archiveReadOnly: false,
    archiveConflict: false,
    pendingCopyId: '',
    voicePollers: {},
  }),

  actions: {
    async init(userUuid = '') {
      const user = String(userUuid || '').trim();
      this.currentUserUuid = user;
      const active = user && !this.sessionId && readActiveSession(user);
      await Promise.all([
        this._loadTemplates(),
        active && this.restoreActiveSession(active, user),
        user && this.refreshHistory(user),
      ]);
    },

    async _loadTemplates() {
      if (!this.templates.length) {
        try {
          const data = await fetchDirectorTemplates();
          this.templates = data.templates || [];
          if (!this.selectedTemplateId && this.templates.length) {
            this.selectedTemplateId = this.templates[0].template_id;
          }
        } catch (err) {
          this.error = err.message || '读取场景预设失败。';
        }
      }

    },

    async _applySnapshot(data, userUuid = '', localSnapshot = undefined, persist = true) {
      this._clearVoicePollers();
      const resolvedUserUuid = data.user_uuid || userUuid || this.currentUserUuid;
      if (localSnapshot === undefined) localSnapshot = await readSceneSnapshot(resolvedUserUuid, data.session_id || '');
      const localVoiceByEvent = new Map(
        (localSnapshot?.events || [])
          .filter((event) => event.event_id && event.voice?.job_id)
          .map((event) => [event.event_id, event.voice]),
      );
      if (this.sessionId !== data.session_id) this.pendingCopyId = '';
      this.sessionId = data.session_id || '';
      this.archiveReadOnly = Boolean(data.archiveReadOnly);
      this.archiveConflict = Boolean(data.archiveConflict);
      this.activeTemplate = data.template || null;
      this.participants = data.participants || [];
      this.sceneState = data.scene_state || {};
      this.contextCheckpoint = data.context_checkpoint || null;
      this.contextCheckpoints = data.context_checkpoints || (data.context_checkpoint ? [data.context_checkpoint] : []);
      this.compactionStatus = '';
      this.cacheWarning = localSnapshot?.warning || '';
      this.events = (data.events || []).map((event) => ({
        ...event,
        voice: normalizeVoice(
          event.voice || localVoiceByEvent.get(event.event_id),
        ),
      }));
      this.turnIndex = data.turn_index || 0;
      this.createdAt = data.created_at || new Date().toISOString();
      this.lastActiveAt = data.last_active_at || this.createdAt;
      this.storyOutline = data.story_outline || '';
      this.selectedCharacterNames = this.participants
        .filter((item) => ['umamusume', 'npc'].includes(item?.actor?.actor_type))
        .map((item) => item.actor.display_name);
      this.queuedEvents = [];
      if (resolvedUserUuid) {
        this.currentUserUuid = resolvedUserUuid;
      }
      if (this.archiveReadOnly) {
        this.cacheWarning = data.archiveNotice || '已打开本机场景，可查看和导出。连接恢复后可重试。';
        return;
      }
      if (this.sessionId && this.currentUserUuid) {
        writeActiveSession(this.currentUserUuid, this.sessionId);
        if (persist) await this._persistCurrentScene();
        this.events.forEach((event) => {
          if (
            event.voice?.job_id
            && (
              !event.voice.audio_url
              || !TERMINAL_TTS_STATES.has(event.voice.status)
            )
          ) {
            this._startVoicePolling(event);
          }
        });
      }
    },

    _currentSnapshot() {
      if (!this.sessionId || !this.currentUserUuid || !this.activeTemplate) {
        return null;
      }
      return {
        schema_version: 1,
        session_id: this.sessionId,
        user_uuid: this.currentUserUuid,
        template: this.activeTemplate,
        story_outline: this.storyOutline || '',
        player: this.participants.find(
          (item) => item?.actor?.actor_id === 'player',
        )?.actor || {
          actor_id: 'player',
          actor_type: 'trainer',
          display_name: '训练员',
          role_in_scene: 'trainer',
        },
        participants: this.participants,
        scene_state: this.sceneState,
        turn_index: this.turnIndex,
        events: this.events.map(eventForBrowserCache),
        context_checkpoint: this.contextCheckpoint,
        context_checkpoints: this.contextCheckpoints,
        created_at: this.createdAt || new Date().toISOString(),
        last_active_at: this.lastActiveAt || new Date().toISOString(),
      };
    },

    async _persistCurrentScene() {
      const snapshot = this._currentSnapshot();
      if (!snapshot) {
        return false;
      }
      let saved;
      try {
        saved = await writeSceneSnapshot(this.currentUserUuid, snapshot);
      } catch (_) {
        if (this.sessionId === snapshot.session_id && this.currentUserUuid === snapshot.user_uuid) {
          this.archiveReadOnly = true;
          this._clearVoicePollers();
          this.cacheWarning = '另一标签页已更新本机场景。可以先导出当前画面，再重新连接以打开最新进度。';
        }
        return false;
      }
      if (this.sessionId === snapshot.session_id && this.currentUserUuid === snapshot.user_uuid) {
        this.cacheWarning = saved ? '' : '浏览器历史保存失败（空间不足或存储不可用），当前场景可能无法在服务重启后恢复。';
      }
      return saved;
    },

    _clearCurrentScene() {
      this._clearVoicePollers();
      this.archiveReadOnly = false;
      this.archiveConflict = false;
      this.pendingCopyId = '';
      this.sessionId = '';
      this.activeTemplate = null;
      this.participants = [];
      this.sceneState = {};
      this.events = [];
      this.contextCheckpoint = null;
      this.contextCheckpoints = [];
      this.compactionStatus = '';
      this.turnIndex = 0;
      this.cacheWarning = '';
      this.createdAt = '';
      this.lastActiveAt = '';
      this.queuedEvents = [];
      this.regeneratingEventId = '';
    },

    _clearVoicePollers() {
      Object.values(this.voicePollers).forEach(
        (timerId) => clearInterval(timerId),
      );
      this.voicePollers = {};
    },

    _startVoicePolling(event) {
      if (!event?.voice?.job_id || !this.currentUserUuid) {
        return;
      }
      const eventId = event.event_id;
      const jobId = event.voice.job_id;
      if (this.voicePollers[eventId]) {
        return;
      }
      let attempts = 0;
      let inFlight = false;
      // Keep polling long enough for queued, sequential Fish Speech jobs.
      const maxAttempts = 1800;
      const poll = async () => {
        if (inFlight) {
          return;
        }
        const currentEvent = this.events.find(
          (item) => item.event_id === eventId,
        );
        if (
          !currentEvent?.voice
          || currentEvent.voice.job_id !== jobId
        ) {
          clearInterval(timerId);
          delete this.voicePollers[eventId];
          return;
        }
        inFlight = true;
        attempts += 1;
        try {
          const job = await fetchTtsJob(
            jobId,
            this.currentUserUuid,
          );
          const target = this.events.find(
            (item) => item.event_id === eventId,
          );
          if (!target?.voice || target.voice.job_id !== jobId) {
            clearInterval(timerId);
            delete this.voicePollers[eventId];
            return;
          }
          // Always update the object held by Pinia. The event passed into this
          // method can be the raw object that existed before Array.push(), and
          // mutating that raw reference does not notify Vue's reactive proxy.
          target.voice = {
            ...target.voice,
            status: job.state || 'queued',
            audio_url: resolveAudioUrl(job.audio_url || ''),
            error: job.error || '',
          };
        } catch (err) {
          const target = this.events.find(
            (item) => item.event_id === eventId,
          );
          if (!target?.voice || target.voice.job_id !== jobId) {
            clearInterval(timerId);
            delete this.voicePollers[eventId];
            return;
          }
          if (err?.status === 404) {
            target.voice = {
              ...target.voice,
              status: 'expired',
              audio_url: '',
            };
          } else {
            target.voice = {
              ...target.voice,
              error: '配音状态查询暂时失败，正在重试。',
            };
          }
        } finally {
          inFlight = false;
        }
        const target = this.events.find(
          (item) => item.event_id === eventId,
        );
        if (!target?.voice || target.voice.job_id !== jobId) {
          clearInterval(timerId);
          delete this.voicePollers[eventId];
          return;
        }
        if (
          TERMINAL_TTS_STATES.has(target.voice.status)
          || attempts >= maxAttempts
        ) {
          clearInterval(timerId);
          delete this.voicePollers[eventId];
          if (
            attempts >= maxAttempts
            && !TERMINAL_TTS_STATES.has(target.voice.status)
          ) {
            target.voice = {
              ...target.voice,
              status: 'expired',
            };
          }
          this._persistCurrentScene();
        }
      };
      const timerId = setInterval(poll, 2000);
      this.voicePollers[eventId] = timerId;
      poll();
    },

    async _loadSessionWithFallback(sessionId, userUuid, local) {
      try {
        return { data: await fetchDirectorSession(sessionId, userUuid) };
      } catch (liveError) {
        if (liveError.status !== 404) throw liveError;
        try {
          return { data: await resumeDirectorHistory(sessionId, userUuid) };
        } catch (historyError) {
          if (historyError.status !== 404 || !local) {
            throw historyError;
          }
          return { data: await recoverDirectorSession(local, userUuid), recovered: true };
        }
      }
    },

    async restoreActiveSession(sessionId, userUuid) {
      return this.resumeScene(sessionId, userUuid);
    },

    async refreshHistory(userUuid = '') {
      const resolvedUserUuid = userUuid || this.currentUserUuid;
      if (!resolvedUserUuid) {
        return;
      }
      this.currentUserUuid = resolvedUserUuid;
      const request = ++this.historyRequest;
      this.hasMoreHistory = false;
      this.isHistoryLoading = true;
      this.historyError = null;
      const deletedIds = new Set(
        readStringArray(deletedIndexKey, resolvedUserUuid),
      );
      const ids = new Set([
        ...readStringArray(historyIndexKey, resolvedUserUuid),
        ...await sceneHistoryCache.list(resolvedUserUuid, localHistoryUser(resolvedUserUuid)),
      ]);
      const localIds = [...ids].filter((id) => !deletedIds.has(id));
      const limit = this.historyLimit;
      const visible = await Promise.all(localIds.slice(0, limit).map(
        (id) => readSceneSnapshot(resolvedUserUuid, id, { trackWrites: false }),
      ));
      if (request !== this.historyRequest) return;
      const localScenes = visible.filter(Boolean).map(snapshotSummary);
      this.hasMoreHistory = localIds.length > limit;
      this.historyScenes = localScenes;
      try {
        const data = await fetchDirectorHistory(resolvedUserUuid, limit + 1);
        if (request !== this.historyRequest) return;
        const merged = new Map(
          (data.scenes || [])
            .filter((scene) => !deletedIds.has(scene.session_id))
            .map((scene) => [scene.session_id, scene]),
        );
        localScenes.forEach((scene) => merged.set(scene.session_id, scene));
        this.hasMoreHistory ||= merged.size > limit || (data.scenes || []).length > limit;
        this.historyScenes = [...merged.values()].sort(
          (left, right) => (
            Date.parse(right.updated_at || 0) - Date.parse(left.updated_at || 0)
          ),
        ).slice(0, limit);
      } catch (err) {
        if (request === this.historyRequest && !localScenes.length) {
          this.historyError = err.message || '读取场景历史失败。';
        }
      } finally {
        if (request === this.historyRequest) this.isHistoryLoading = false;
      }
    },

    async showMoreHistory() {
      if (!this.hasMoreHistory) return;
      this.historyLimit += SCENES_PER_PAGE;
      await this.refreshHistory();
    },

    async resumeScene(sessionId, userUuid = '') {
      const resolvedUserUuid = userUuid || this.currentUserUuid;
      if (!resolvedUserUuid || !sessionId || this.isRestoring) {
        return false;
      }
      this.isRestoring = true;
      this.error = null;
      this.historyError = null;
      const local = await readSceneSnapshot(resolvedUserUuid, sessionId);
      try {
        if (local) {
          await this._applySnapshot({ ...local, archiveReadOnly: true, archiveNotice: '已打开本机场景，正在连接服务器。' }, resolvedUserUuid, local);
        }
        const { data, recovered } = await this._loadSessionWithFallback(sessionId, resolvedUserUuid, local);
        const audits = new Set((data.context_checkpoints || []).map((cp) => cp.checkpoint_id));
        const missingMemory = !recovered && (Number(local?.context_checkpoint?.revision || 0) > Number(data.context_checkpoint?.revision || 0)
          || local?.context_checkpoints?.some((cp) => !audits.has(cp.checkpoint_id)));
        if (local && (!includesLocalScene(data, local) || missingMemory)) {
          this.archiveConflict = true;
          this.cacheWarning = '服务器场景与本机进度不同。可将本机进度另存为新场景后继续。';
          return true;
        }
        const persist = !local || !sceneHistoryCache.hasRevision(resolvedUserUuid, sessionId)
          || local.events.length !== data.events?.length || local.turn_index !== data.turn_index
          || JSON.stringify(local.context_checkpoint) !== JSON.stringify(data.context_checkpoint)
          || JSON.stringify(local.context_checkpoints) !== JSON.stringify(data.context_checkpoints);
        await this._applySnapshot(data, resolvedUserUuid, local, persist);
        return true;
      } catch (err) {
        if (local) {
          this.cacheWarning = `本机场景可查看和导出。连接或恢复失败，重试即可重新连接。${err.message || ''}`;
          return true;
        }
        this.historyError = err.message || '恢复场景失败。';
        return false;
      } finally {
        this.isRestoring = false;
      }
    },

    async continueLocalCopy() {
      if (!this.archiveConflict || this.isRestoring) return false;
      this.isRestoring = true;
      try {
        const local = await readSceneSnapshot(this.currentUserUuid, this.sessionId);
        if (!local) throw new Error('无法读取本机场景。');
        this.pendingCopyId ||= newArchiveId();
        const id = this.pendingCopyId;
        const rebind = (cp) => cp?.session_id === local.session_id ? { ...cp, session_id: id } : cp;
        const copy = { ...local, session_id: id, context_checkpoint: rebind(local.context_checkpoint),
          context_checkpoints: (local.context_checkpoints || []).map(rebind) };
        const data = await recoverDirectorSession(copy, this.currentUserUuid);
        if (!includesLocalScene(data, copy)) throw new Error('新场景的进度与本机存档不一致。');
        await this._applySnapshot(data, this.currentUserUuid, local);
        return true;
      } catch (err) {
        this.cacheWarning = err.message || '暂时无法另存场景，可重试。';
        return false;
      } finally {
        this.isRestoring = false;
      }
    },

    async deleteHistoryScene(sessionId, userUuid = '') {
      const resolvedUserUuid = userUuid || this.currentUserUuid;
      if (!resolvedUserUuid || !sessionId) {
        return false;
      }
      this.isHistoryLoading = true;
      this.historyError = null;
      try {
        await removeSceneSnapshot(resolvedUserUuid, sessionId);
      } catch (_err) {
        this.historyError = '浏览器场景缓存未能删除，请重试。';
        this.isHistoryLoading = false;
        return false;
      }
      markSceneDeleted(resolvedUserUuid, sessionId);
      this.historyScenes = this.historyScenes.filter(
        (item) => item.session_id !== sessionId,
      );
      if (this.sessionId === sessionId) {
        this._clearCurrentScene();
        clearActiveSession(resolvedUserUuid);
      }
      try {
        await deleteDirectorHistory(sessionId, resolvedUserUuid);
        return true;
      } catch (err) {
        this.historyError = '浏览器历史已删除；后端当前不可用，残留记录将在服务端可用时忽略。';
        return true;
      } finally {
        this.isHistoryLoading = false;
      }
    },

    setTemplate(templateId) {
      if (!this.sessionId) {
        this.selectedTemplateId = templateId;
        this.sceneSource = 'preset';
      }
    },

    setSceneSource(source) {
      if (!this.sessionId && ['preset', 'custom'].includes(source)) {
        this.sceneSource = source;
        this.error = null;
      }
    },

    toggleCharacter(name, maxParticipants = 3) {
      if (this.sessionId) {
        return;
      }
      if (this.selectedCharacterNames.includes(name)) {
        this.selectedCharacterNames = this.selectedCharacterNames.filter(
          (item) => item !== name,
        );
        return;
      }
      if (this.selectedCharacterNames.length >= maxParticipants) {
        this.error = `最多选择 ${maxParticipants} 个角色。`;
        return;
      }
      this.selectedCharacterNames.push(name);
      this.error = null;
    },

    setInputMode(mode) {
      if (DIALOGUE_INPUT_MODES[mode]) {
        this.inputMode = mode;
      }
    },

    queueEvent(content) {
      if (this.archiveReadOnly) return false;
      const limitError = inputBatchError([...this.queuedEvents.map((event) => event.content), content]);
      if (limitError) { this.error = limitError; return false; }
      const text = String(content || '').trim();
      if (!text) {
        this.error = '请输入要加入的事件。';
        return false;
      }
      this.queuedEvents.push(queuedEvent(text, this.inputMode));
      this.error = null;
      return true;
    },

    removeQueuedEvent(eventId) {
      this.queuedEvents = this.queuedEvents.filter((item) => item.id !== eventId);
    },

    clearQueuedEvents() {
      this.queuedEvents = [];
    },

    async createScene(userUuid) {
      if (this.sceneSource === 'preset' && !this.selectedTemplateId) {
        this.error = '请选择场景预设。';
        return false;
      }
      if (this.sceneSource === 'custom' && !this.customScene.location.trim()) {
        this.error = '自定义场景必须填写地点。';
        return false;
      }
      if (!this.selectedCharacterNames.length) {
        this.error = '请至少选择一个角色。';
        return false;
      }
      this.isLoading = true;
      this.error = null;
      this.currentUserUuid = userUuid || this.currentUserUuid;
      try {
        const customScene = this.sceneSource === 'custom'
          ? {
            name: this.customScene.name.trim() || '自定义场景',
            initial_state: {
              location: this.customScene.location.trim(),
              sub_location: this.customScene.subLocation.trim() || null,
              time: this.customScene.time.trim(),
              weather: this.customScene.weather.trim(),
              lighting: this.customScene.lighting.trim(),
              atmosphere: this.customScene.atmosphere.trim(),
              ambient_sound: this.customScene.ambientSound.trim(),
              props: this.customScene.props
                .split(/[，,、]/)
                .map((item) => item.trim())
                .filter(Boolean),
            },
            opening_narration: this.customScene.openingNarration.trim(),
            tags: ['自定义'],
          }
          : null;
        const data = await createDirectorSession(
          this.sceneSource === 'preset' ? this.selectedTemplateId : '',
          this.selectedCharacterNames,
          userUuid,
          customScene,
          this.storyOutline.trim(),
        );
        await this._applySnapshot(data, userUuid);
        await this.refreshHistory(userUuid);
        return Boolean(this.sessionId);
      } catch (err) {
        this.error = err.message || '创建导演场景失败。';
        return false;
      } finally {
        this.isLoading = false;
      }
    },

    async resetScene() {
      const sessionId = this.sessionId;
      const wasReadOnly = this.archiveReadOnly;
      const userUuid = this.currentUserUuid;
      this._clearCurrentScene();
      clearActiveSession(userUuid);
      this.error = null;
      if (sessionId && !wasReadOnly) {
        try {
          await deleteDirectorSession(sessionId, userUuid);
        } catch (_err) {
          // Local reset is still complete; server TTL will remove stale state.
        }
      }
      await this.refreshHistory(userUuid);
    },

    _appendEvent(event) {
      if (!event?.event_id) {
        return;
      }
      if (this.events.some((item) => item.event_id === event.event_id)) {
        return;
      }
      const normalizedEvent = {
        ...event,
        voice: normalizeVoice(event.voice),
      };
      this.events.push(normalizedEvent);
      if (normalizedEvent.voice?.job_id) {
        this._startVoicePolling(normalizedEvent);
      }
      this.turnIndex = Math.max(this.turnIndex, Number(event.turn_index || 0));
      if (event.scene_patch && typeof event.scene_patch === 'object') {
        const patch = Object.fromEntries(
          Object.entries(event.scene_patch)
            .filter(([, value]) => value !== null && value !== undefined),
        );
        this.sceneState = { ...this.sceneState, ...patch };
      }
      this.lastActiveAt = new Date().toISOString();
      this._persistCurrentScene();
    },

    async regenerateReply(event, generateVoice = false) {
      if (
        !this.sessionId || this.archiveReadOnly
        || this.isLoading
        || !event?.event_id
      ) {
        return false;
      }
      const eventId = event.event_id;
      const jobId = event.voice?.job_id || '';
      const timerId = this.voicePollers[eventId];
      if (timerId) {
        clearInterval(timerId);
        delete this.voicePollers[eventId];
      }
      this.isLoading = true;
      this.regeneratingEventId = eventId;
      this.error = null;
      try {
        if (jobId) {
          try {
            await cancelTtsJob(jobId, this.currentUserUuid);
          } catch (_err) {
            // A ready, expired, or already removed job must not block retry.
          }
        }
        const data = await regenerateDirectorReply(
          this.sessionId,
          eventId,
          this.currentUserUuid,
          generateVoice,
        );
        const replacement = {
          ...(data.event || {}),
          voice: normalizeVoice(data.event?.voice),
        };
        const index = this.events.findIndex(
          (item) => item.event_id === eventId,
        );
        if (index < 0 || !replacement.event_id) {
          throw new Error('重新生成的角色回复无法匹配原事件。');
        }
        this.events.splice(index, 1, replacement);
        if (replacement.voice?.job_id) {
          this._startVoicePolling(replacement);
        }
        if (data.scene_state) {
          this.sceneState = data.scene_state;
        }
        this.lastActiveAt = new Date().toISOString();
        this._persistCurrentScene();
        return true;
      } catch (err) {
        this.error = err.message || '重新生成角色回复失败。';
        const current = this.events.find(
          (item) => item.event_id === eventId,
        );
        if (
          current?.voice?.job_id
          && !TERMINAL_TTS_STATES.has(current.voice.status)
        ) {
          this._startVoicePolling(current);
        }
        return false;
      } finally {
        if (this.regeneratingEventId === eventId) {
          this.regeneratingEventId = '';
        }
        this.isLoading = false;
      }
    },

    async sendTurn(content = '', generateVoice = false) {
      if (!this.sessionId || this.archiveReadOnly || this.isLoading) {
        return false;
      }
      const limitError = inputBatchError([...this.queuedEvents.map((event) => event.content), ...(content ? [content] : [])]);
      if (limitError) { this.error = limitError; return false; }
      const text = String(content || '').trim();
      const outgoing = [...this.queuedEvents];
      if (text) {
        outgoing.push(queuedEvent(text, this.inputMode));
      }
      if (!outgoing.length) {
        this.error = '请输入内容或先加入事件。';
        return false;
      }

      this.queuedEvents = [];
      this.isLoading = true;
      this.error = null;
      this.compactionStatus = '';
      let inputAccepted = false;
      try {
        await directorTurnStream(
          this.sessionId,
          outgoing.map((event) => ({
            content: event.content,
            speaker: event.speaker,
            event_type: event.event_type,
          })),
          this.currentUserUuid,
          generateVoice,
          ({ type, data }) => {
            if (type === 'scene_event' || type === 'character_reply') {
              inputAccepted = true;
              this._appendEvent(data);
            } else if (type === 'context_status') {
              if (data?.phase === 'compacting') {
                const label = data.stage === 'shrinking' ? '摘要超出预算，正在精简'
                  : data.reused ? '已复用完成的剧情分段' : '正在整理共享剧情记忆';
                this.compactionStatus = data.chunks
                  ? `${label}（${data.chunk}/${data.chunks}）…`
                  : `${label}…`;
              } else if (data?.phase === 'compacted' && data.checkpoint) {
                this.contextCheckpoint = data.checkpoint;
                this.contextCheckpoints = [
                  ...this.contextCheckpoints.filter((item) => item.checkpoint_id !== data.checkpoint.checkpoint_id),
                  data.checkpoint,
                ];
                this.compactionStatus = '剧情记忆已整理，正在生成回应…';
                this._persistCurrentScene();
              }
            } else if (type === 'scene_state') {
              this.sceneState = data || {};
              this.lastActiveAt = new Date().toISOString();
              this._persistCurrentScene();
            } else if (type === 'error') {
              this.error = data?.detail || '导演模式执行失败。';
            }
          },
        );
        this.lastActiveAt = new Date().toISOString();
        await this._persistCurrentScene();
        return !this.error;
      } catch (err) {
        this.error = this.error || err.message || '导演模式执行失败。';
        return false;
      } finally {
        if (this.error && !inputAccepted) this.queuedEvents = outgoing;
        this.compactionStatus = '';
        this.isLoading = false;
      }
    },
  },
});

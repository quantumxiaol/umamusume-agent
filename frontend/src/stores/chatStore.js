// frontend/src/stores/chatStore.js
import { defineStore } from 'pinia';
import { dialogueHistoryCache } from '@/services/historyCache';
import { localHistoryUser, restoreLocalOwner } from '@/services/browserIdentity';
import { rateLimits } from '@/services/rateLimit';
import { inputBatchError, assertHistorySize, assertHistoryFileSize } from '@/services/inputLimits';
import {
  API_BASE_URL,
  getBrowserUserUuid,
  fetchCharacters,
  fetchCapabilities,
  loadCharacter,
  chatOnce,
  chatStream,
  fetchHistory,
  fetchDialogueContext,
  importHistory,
  clearHistory,
  fetchTtsJob,
} from '@/services/api';

const HISTORY_SCHEMA_VERSION = 2;
const EVENT_SCHEMA_VERSION = 1;
const TTS_ENABLED = import.meta.env.VITE_ENABLE_TTS === 'true';
const VOICE_ENABLED_STORAGE_KEY = 'umamusume_voice_enabled_v1';
const TERMINAL_TTS_STATES = new Set(['ready', 'failed', 'cancelled', 'expired']);

const readVoiceEnabledPreference = () => {
  if (!TTS_ENABLED || typeof localStorage === 'undefined') {
    return false;
  }
  try {
    return localStorage.getItem(VOICE_ENABLED_STORAGE_KEY) === 'true';
  } catch (_err) {
    return false;
  }
};

const writeVoiceEnabledPreference = (value) => {
  if (!TTS_ENABLED || typeof localStorage === 'undefined') {
    return;
  }
  try {
    localStorage.setItem(
      VOICE_ENABLED_STORAGE_KEY,
      value ? 'true' : 'false',
    );
  } catch (_err) {
    // TTS still works for the current page when browser storage is disabled.
  }
};

export const DIALOGUE_INPUT_MODES = Object.freeze({
  dialogue: {
    eventType: 'dialogue',
    label: '训练员对白',
    shortLabel: '对白',
    placeholder: '输入训练员要说的话，Enter 发送，Shift+Enter 换行',
    speaker: {
      actor_id: 'player',
      actor_type: 'trainer',
      display_name: '训练员',
      role_in_scene: 'trainer',
    },
  },
  action: {
    eventType: 'action',
    label: '训练员动作',
    shortLabel: '动作',
    placeholder: '描述训练员的动作，例如：把毛巾递给她。',
    speaker: {
      actor_id: 'player',
      actor_type: 'trainer',
      display_name: '训练员',
      role_in_scene: 'trainer',
    },
  },
  scene_event: {
    eventType: 'scene_event',
    label: '环境事件',
    shortLabel: '环境',
    placeholder: '描述时间、天气或环境变化，例如：夜幕降临，开始下起小雨。',
    speaker: {
      actor_id: 'narrator',
      actor_type: 'narrator',
      display_name: '环境',
      role_in_scene: 'environment',
    },
  },
});

const normalizeActor = (value) => {
  if (!value || typeof value !== 'object' || Array.isArray(value)) {
    return null;
  }
  const actorId = String(value.actor_id || value.actorId || '').trim();
  const actorType = String(value.actor_type || value.actorType || '').trim();
  const displayName = String(value.display_name || value.displayName || '').trim();
  if (!actorId || !actorType || !displayName) {
    return null;
  }
  return {
    actor_id: actorId,
    actor_type: actorType,
    display_name: displayName,
    ...(value.character_id || value.characterId ? {
      character_id: value.character_id || value.characterId,
    } : {}),
    ...(value.role_in_scene || value.roleInScene ? {
      role_in_scene: value.role_in_scene || value.roleInScene,
    } : {}),
  };
};

const inputModeFromEvent = (actor, eventType) => {
  if (eventType === 'scene_event' || eventType === 'narration' || actor?.actor_type === 'narrator') {
    return 'scene_event';
  }
  if (eventType === 'action') {
    return 'action';
  }
  return 'dialogue';
};

const createDialogueEvent = (inputMode) => {
  const normalizedMode = DIALOGUE_INPUT_MODES[inputMode] ? inputMode : 'dialogue';
  const preset = DIALOGUE_INPUT_MODES[normalizedMode];
  return {
    inputMode: normalizedMode,
    speaker: { ...preset.speaker },
    event_type: preset.eventType,
  };
};

const createQueuedEvent = (content, inputMode) => {
  const event = createDialogueEvent(inputMode);
  return {
    id: `queued-${Date.now()}-${Math.random().toString(16).slice(2)}`,
    content: String(content || '').trim(),
    ...event,
  };
};

const queuedEventToRequest = (event) => ({
  content: event.content,
  speaker: event.speaker,
  event_type: event.event_type,
  ...(event.target_actor_ids?.length ? {
    target_actor_ids: [...event.target_actor_ids],
  } : {}),
});

const createMessage = (role, content, extra = {}) => ({
  id: extra.id || `${role}-${Date.now()}-${Math.random().toString(16).slice(2)}`,
  role,
  content,
  action: extra.action || '',
  dialogue: extra.dialogue || (role === 'assistant' ? content : ''),
  legacyReply: extra.legacyReply || '',
  modelContent: extra.modelContent || extra.model_content || '',
  voice: normalizeVoiceReference(extra.voice || extra.tts),
  status: extra.status || 'ready',
  renderMode: extra.renderMode || 'structured',
  createdAt: extra.createdAt || new Date().toISOString(),
  schemaVersion: extra.schemaVersion || extra.schema_version || (role === 'assistant' ? HISTORY_SCHEMA_VERSION : undefined),
  sourceFormat: extra.sourceFormat || extra.source_format || (role === 'assistant' ? 'legacy_text' : 'text'),
  actor: normalizeActor(extra.actor || extra.speaker),
  eventType: extra.eventType || extra.event_type || '',
  targetActorIds: Array.isArray(extra.targetActorIds || extra.target_actor_ids)
    ? [...(extra.targetActorIds || extra.target_actor_ids)]
    : [],
  eventSchemaVersion: extra.eventSchemaVersion || extra.event_schema_version || undefined,
  inputMode: extra.inputMode || inputModeFromEvent(
    normalizeActor(extra.actor || extra.speaker),
    extra.eventType || extra.event_type || '',
  ),
  utteranceId: extra.utteranceId || extra.utterance_id || '',
});

const resolveAudioUrl = (url) => {
  if (!url) {
    return '';
  }
  if (url.startsWith('http://') || url.startsWith('https://')) {
    return url;
  }
  if (url.startsWith('/')) {
    return `${API_BASE_URL}${url}`;
  }
  return url;
};

const normalizeVoiceReference = (value) => {
  if (!value || typeof value !== 'object' || Array.isArray(value)) {
    return null;
  }
  const jobId = String(value.job_id || value.jobId || '').trim();
  if (!jobId) {
    return null;
  }
  return {
    requested: true,
    job_id: jobId,
    status: String(value.state || value.status || 'queued'),
    audio_url: resolveAudioUrl(value.audio_url || value.audioUrl || ''),
    error: String(value.error || ''),
  };
};

const normalizeMarkdownText = (text) => {
  const normalized = String(text || '').replace(/\r\n/g, '\n').trim();
  return normalized || '_空消息_';
};

const sanitizeFilenamePart = (value) => {
  const sanitized = String(value || 'conversation')
    .trim()
    .replace(/[\\/:*?"<>|]/g, '-')
    .replace(/\s+/g, '-')
    .replace(/-+/g, '-')
    .slice(0, 80);
  return sanitized || 'conversation';
};

const markdownTimestamp = () => new Date().toISOString().replace(/[:.]/g, '-');

const writeTextToClipboard = async (text) => {
  if (navigator.clipboard?.writeText) {
    try {
      await navigator.clipboard.writeText(text);
      return;
    } catch (_err) {
      // Fall back for browsers that expose Clipboard API but block it by policy.
    }
  }

  const textarea = document.createElement('textarea');
  textarea.value = text;
  textarea.setAttribute('readonly', '');
  textarea.style.position = 'fixed';
  textarea.style.left = '-9999px';
  textarea.style.top = '0';
  document.body.appendChild(textarea);
  textarea.focus();
  textarea.select();

  const copied = document.execCommand('copy');
  document.body.removeChild(textarea);
  if (!copied) {
    throw new Error('当前浏览器不允许写入剪贴板。');
  }
};

const downloadTextFile = (filename, text, mimeType = 'text/plain;charset=utf-8') => {
  const blob = new Blob([text], { type: mimeType });
  const url = URL.createObjectURL(blob);
  const anchor = document.createElement('a');
  anchor.href = url;
  anchor.download = filename;
  document.body.appendChild(anchor);
  anchor.click();
  document.body.removeChild(anchor);
  URL.revokeObjectURL(url);
};

const normalizeRole = (value) => {
  const rawRole = String(value || '').trim().toLowerCase();
  if (rawRole === 'assistant' || rawRole === '角色') {
    return 'assistant';
  }
  if (rawRole === 'user' || rawRole === '训练员') {
    return 'user';
  }
  return '';
};

const eventMetadataFromRecord = (record) => {
  const speaker = typeof record?.speaker === 'object' ? record.speaker : null;
  const actor = normalizeActor(record?.actor || speaker);
  const eventType = String(record?.eventType || record?.event_type || '').trim();
  const rawTargetActorIds = record?.targetActorIds || record?.target_actor_ids;
  const targetActorIds = Array.isArray(rawTargetActorIds)
    ? rawTargetActorIds.map((value) => String(value || '').trim()).filter(Boolean)
    : [];
  const eventSchemaVersion = record?.eventSchemaVersion || record?.event_schema_version;

  return {
    ...(actor ? { actor } : {}),
    ...(eventType ? { event_type: eventType } : {}),
    ...(targetActorIds.length ? { target_actor_ids: targetActorIds } : {}),
    ...(eventSchemaVersion ? { event_schema_version: eventSchemaVersion } : {}),
  };
};

const parseJsonObjectText = (text) => {
  const rawText = String(text || '').trim();
  if (!rawText) {
    return null;
  }

  const candidates = [rawText];
  const fenced = rawText.match(/^```(?:json)?\s*([\s\S]*?)\s*```$/i);
  if (fenced) {
    candidates.push((fenced[1] || '').trim());
  }

  for (const candidate of candidates) {
    try {
      const payload = JSON.parse(candidate);
      if (payload && typeof payload === 'object' && !Array.isArray(payload)) {
        return payload;
      }
    } catch (_err) {
      // Try the next candidate.
    }
  }
  return null;
};

const splitLegacyAssistantText = (text) => {
  const rawText = String(text || '').trim();
  if (!rawText) {
    return { action: '无', dialogue: '', sourceFormat: 'empty' };
  }

  const actionLines = [];
  const dialogueLines = [];
  let captureDialogue = false;
  const actionMarkers = ['动作：', '动作:', '神态：', '神态:', '场景：', '场景:'];
  const dialogueMarkers = ['对白：', '对白:', '台词：', '台词:', '对话：', '对话:', 'TTS：', 'TTS:'];

  rawText.split(/\n/).forEach((line) => {
    const stripped = line.trim().replace(/^>\s*/, '');
    if (!stripped) {
      return;
    }
    const actionMarker = actionMarkers.find((marker) => stripped.startsWith(marker));
    if (actionMarker) {
      captureDialogue = false;
      const content = stripped.slice(actionMarker.length).trim();
      const inlineDialogueMarker = dialogueMarkers.find((marker) => content.includes(marker));
      if (inlineDialogueMarker) {
        const index = content.indexOf(inlineDialogueMarker);
        actionLines.push(content.slice(0, index).trim());
        dialogueLines.push(content.slice(index + inlineDialogueMarker.length).trim());
        captureDialogue = true;
      } else if (content) {
        actionLines.push(content);
      }
      return;
    }
    const dialogueMarker = dialogueMarkers.find((marker) => stripped.startsWith(marker));
    if (dialogueMarker) {
      captureDialogue = true;
      const content = stripped.slice(dialogueMarker.length).trim();
      if (content) {
        dialogueLines.push(content);
      }
      return;
    }
    if (captureDialogue) {
      dialogueLines.push(stripped);
    } else {
      actionLines.push(stripped);
    }
  });

  if (dialogueLines.length) {
    return {
      action: actionLines.join(' ').trim() || '无',
      dialogue: dialogueLines.join(' ').trim(),
      sourceFormat: 'legacy_text',
    };
  }

  return {
    action: '无',
    dialogue: rawText,
    sourceFormat: 'plain_text',
  };
};

const toLegacyReply = ({ action, dialogue }) => (
  `动作：${String(action || '无').trim() || '无'}\n对白：${String(dialogue || '').trim()}`
);

const parseAssistantRecord = (record) => {
  const content = String(record?.content || record?.text || '').trim();
  const explicitAction = typeof record?.action === 'string' ? record.action.trim() : '';
  const explicitDialogue = typeof record?.dialogue === 'string' ? record.dialogue.trim() : '';
  const explicitSource = record?.sourceFormat || record?.source_format || '';

  if (explicitDialogue) {
    return {
      action: explicitAction || '无',
      dialogue: explicitDialogue,
      sourceFormat: explicitSource || 'json_v2',
    };
  }

  const jsonPayload = parseJsonObjectText(content);
  if (jsonPayload && typeof jsonPayload.dialogue === 'string' && jsonPayload.dialogue.trim()) {
    return {
      action: typeof jsonPayload.action === 'string' && jsonPayload.action.trim() ? jsonPayload.action.trim() : '无',
      dialogue: jsonPayload.dialogue.trim(),
      sourceFormat: explicitSource || 'json_v2',
    };
  }

  return splitLegacyAssistantText(content);
};

const normalizeConversationRecord = (record) => {
  const legacySpeaker = typeof record?.speaker === 'string' ? record.speaker : '';
  const role = normalizeRole(record?.role || legacySpeaker);
  if (!role) {
    return null;
  }

  const timestamp = record?.timestamp || record?.createdAt || record?.created_at || new Date().toISOString();
  const eventMetadata = eventMetadataFromRecord(record);
  if (role === 'user') {
    const content = String(record?.content || record?.text || '').trim();
    if (!content) {
      return null;
    }
    return {
      role: 'user',
      content,
      timestamp,
      schemaVersion: HISTORY_SCHEMA_VERSION,
      ...eventMetadata,
    };
  }

  const parsed = parseAssistantRecord(record);
  if (!parsed.dialogue) {
    return null;
  }

  return {
    role: 'assistant',
    content: parsed.dialogue,
    action: parsed.action || '无',
    dialogue: parsed.dialogue,
    legacyReply: toLegacyReply(parsed),
    modelContent: record.modelContent || record.model_content || '',
    timestamp,
    schemaVersion: record?.schemaVersion || record?.schema_version || HISTORY_SCHEMA_VERSION,
    sourceFormat: parsed.sourceFormat || 'legacy_text',
    utteranceId: record?.utteranceId || record?.utterance_id || '',
    voice: normalizeVoiceReference(record?.voice || record?.tts),
    ...eventMetadata,
  };
};

const normalizeConversationRecords = (records) => {
  if (!Array.isArray(records)) {
    return [];
  }

  return records.map(normalizeConversationRecord).filter(Boolean);
};

// Old archives may predate actor, target and utterance IDs. Compare the shared
// roleplay content, independently of playback state and browser timestamps.
const sameHistoryMessage = (a, b) => (
  a.role === b.role && a.content === b.content && a.action === b.action
  && (!a.event_type || !b.event_type || a.event_type === b.event_type)
  && (!a.actor || !b.actor || a.actor.actor_id === b.actor.actor_id)
  && (!a.utteranceId || !b.utteranceId || a.utteranceId === b.utteranceId)
  && (!a.target_actor_ids?.length || !b.target_actor_ids?.length
    || JSON.stringify(a.target_actor_ids) === JSON.stringify(b.target_actor_ids))
);

const messageToRecord = (message) => ({
  role: message.role === 'assistant' ? 'assistant' : 'user',
  content: message.content || '',
  ...(message.role === 'assistant' ? {
    action: message.action || '无',
    model_content: message.modelContent || '',
    dialogue: message.dialogue || message.content || '',
    legacyReply: message.legacyReply || toLegacyReply({
      action: message.action || '无',
      dialogue: message.dialogue || message.content || '',
    }),
    schemaVersion: message.schemaVersion || HISTORY_SCHEMA_VERSION,
    sourceFormat: message.sourceFormat || 'json_v2',
  } : {
    schemaVersion: HISTORY_SCHEMA_VERSION,
  }),
  createdAt: message.createdAt || new Date().toISOString(),
  ...(message.actor ? { actor: message.actor } : {}),
  ...(message.eventType ? { event_type: message.eventType } : {}),
  ...(message.targetActorIds?.length ? { target_actor_ids: [...message.targetActorIds] } : {}),
  ...(message.eventSchemaVersion ? { event_schema_version: message.eventSchemaVersion } : {}),
  ...(message.utteranceId ? { utterance_id: message.utteranceId } : {}),
  ...(message.voice?.job_id ? {
    tts: {
      requested: true,
      job_id: message.voice.job_id,
      status: message.voice.status || 'queued',
    },
  } : {}),
});

const readHistoryCache = async (userUuid, characterName, options) => {
  if (!userUuid || !characterName) return { savedAt: '', messages: [] };
  try {
    const payload = restoreLocalOwner(await dialogueHistoryCache.read(userUuid, characterName, localHistoryUser(userUuid), options), userUuid);
    return { ...payload, messages: normalizeConversationRecords(payload.messages || []) };
  } catch (_err) {
    return { savedAt: '', messages: [], warning: '无法读取浏览器缓存，请导出历史备份。' };
  }
};

const parseMarkdownConversation = (text) => {
  const records = [];
  const lines = String(text || '').replace(/\r\n/g, '\n').split('\n');
  let currentRole = '';
  let currentContent = [];

  const pushCurrent = () => {
    const content = currentContent.join('\n').trim();
    if (currentRole && content) {
      records.push({ role: currentRole, content });
    }
    currentContent = [];
  };

  lines.forEach((line) => {
    if (/^##\s+JSON\s*$/i.test(line.trim())) {
      pushCurrent();
      currentRole = '';
      return;
    }

    const headingMatch = line.match(/^###\s+\d+\.\s+(.+?)(?:（[^）]*）)?\s*$/);
    if (headingMatch) {
      pushCurrent();
      const speaker = (headingMatch[1] || '').trim().toLowerCase();
      currentRole = speaker === '训练员' || speaker === 'user' ? 'user' : 'assistant';
      return;
    }

    if (currentRole) {
      currentContent.push(line);
    }
  });

  pushCurrent();
  return normalizeConversationRecords(records);
};

const parseJsonConversationPayload = (payload) => {
  if (!payload) {
    return [];
  }
  const records = normalizeConversationRecords(Array.isArray(payload) ? payload : payload.messages);
  records.archiveOwner = payload.user_uuid;
  records.contextCheckpoint = payload.context_checkpoint || null;
  records.contextCheckpoints = payload.context_checkpoints || null;
  return records;
};

const parseMarkdownEmbeddedJson = (text) => {
  const rawText = String(text || '');
  const matches = [...rawText.matchAll(/(?:^|\n)```json\s*\n([\s\S]*?)\n```[ \t]*(?=\n|$)/gi)];
  for (let index = matches.length - 1; index >= 0; index -= 1) {
    try {
      const payload = JSON.parse(matches[index][1]);
      const records = parseJsonConversationPayload(payload);
      if (records.length) {
        return records;
      }
    } catch (_err) {
      // Try earlier JSON blocks or legacy Markdown parsing.
    }
  }
  return [];
};

const parseImportedConversationText = (text) => {
  const rawText = String(text || '').trim();
  if (!rawText) {
    return [];
  }

  try {
    const payload = JSON.parse(rawText);
    const records = parseJsonConversationPayload(payload);
    if (records.length) {
      return records;
    }
  } catch (_err) {
    // Fall through to Markdown parsing.
  }

  const embeddedRecords = parseMarkdownEmbeddedJson(rawText);
  if (embeddedRecords.length) {
    return embeddedRecords;
  }

  return parseMarkdownConversation(rawText);
};

export const useChatStore = defineStore('chat', {
  state: () => ({
    characters: [],
    capabilities: {},
    dialogueEventsEnabled: false,
    contextEventBatchEnabled: false,
    inputMode: 'dialogue',
    userUuid: '',
    legacyBrowserUuid: '',
    hasRestoredArchive: false,
    selectedCharacter: '',
    characterId: '',
    sessionId: '',
    systemPrompt: '',
    voicePreviewUrl: '',
    restoredHistoryMessages: 0,
    historyCharacters: [],
    historyReadOnly: false,
    selectionVersion: 0,
    isSelecting: false,
    messages: [],
    queuedEvents: [],
    isLoading: false,
    error: null,
    exportNotice: '',
    contextCheckpoint: null,
    contextCheckpoints: [],
    compactionStatus: '',
    cacheWarning: '',
    failedDraft: '',
    cachedMessageCount: 0,
    cachedSavedAt: '',
    streamMode: true,
    voiceEnabled: readVoiceEnabledPreference(),
    currentAssistantId: '',
    voicePollers: {},
  }),

  actions: {
    async initCharacters() {
      try {
        this.userUuid = await getBrowserUserUuid();
        const legacy = localHistoryUser(this.userUuid);
        this.legacyBrowserUuid = legacy === this.userUuid ? '' : legacy;
      } catch (error) {
        this.error = error.message;
        return;
      }
      const localCharacters = await dialogueHistoryCache.list(this.userUuid, localHistoryUser(this.userUuid));
      this.characters = localCharacters;
      const [charactersResult, capabilitiesResult] = await Promise.allSettled([
        fetchCharacters(),
        fetchCapabilities(),
      ]);

      if (charactersResult.status === 'fulfilled') {
        this.characters = [...new Set([...(charactersResult.value.characters || []), ...localCharacters])];
      } else {
        this.error = charactersResult.reason?.message || '获取角色失败。';
      }

      if (capabilitiesResult.status === 'fulfilled') {
        const capabilities = capabilitiesResult.value || {};
        this.capabilities = capabilities;
        this.dialogueEventsEnabled = Number(capabilities.dialogue_events || 0) >= EVENT_SCHEMA_VERSION;
        this.contextEventBatchEnabled = Number(capabilities.context_event_batch || 0) >= 1;
      } else {
        // Local backups remain readable while the backend protocol is unavailable.
        this.capabilities = {};
        this.dialogueEventsEnabled = false;
        this.contextEventBatchEnabled = false;
      }
    },

    async selectCharacter(name, forceRebuild = false, { recoverCache = true } = {}) {
      if (!name) {
        return;
      }
      const version = ++this.selectionVersion;
      this.isLoading = true;
      this.isSelecting = true;
      this.error = null;
      this.selectedCharacter = name;
      this.sessionId = '';
      this.characterId = '';
      this.systemPrompt = '';
      this.voicePreviewUrl = '';
      this.queuedEvents = [];
      this.messages = [];
      this.contextCheckpoint = null;
      this.contextCheckpoints = [];
      this.restoredHistoryMessages = 0;
      this.cachedMessageCount = 0;
      this.cachedSavedAt = '';
      this.hasRestoredArchive = false;
      this.historyReadOnly = true;
      this.cacheWarning = '';
      this.exportNotice = '';
      this.compactionStatus = '';
      this._clearVoicePollers();
      try {
        const userUuid = this.userUuid || await getBrowserUserUuid();
        const cached = await readHistoryCache(userUuid, name);
        if (version !== this.selectionVersion) return;
        this.userUuid = userUuid;
        if (recoverCache) this._showCachedHistory(cached);
        const data = await loadCharacter(name, forceRebuild, userUuid);
        if (version !== this.selectionVersion) return;
        if (data.error) throw new Error(data.error);
        this.userUuid = data.user_uuid || userUuid;
        this.characterId = data.character_id || '';
        this.sessionId = data.session_id || '';
        this.systemPrompt = data.system_prompt || '';
        this.voicePreviewUrl = TTS_ENABLED ? resolveAudioUrl(data.voice_preview_url || '') : '';
        await this.refreshHistory(name, { recoverCache, cached, sessionData: data });
      } catch (err) {
        if (version !== this.selectionVersion) return;
        this.error = err.message || '加载角色失败。';
        if (this.messages.length) this.cacheWarning = '已打开本机存档，可查看和导出。连接恢复后点「查看历史」继续。';
      } finally {
        if (version === this.selectionVersion) {
          this.isLoading = false;
          this.isSelecting = false;
        }
      }
    },

    _showCachedHistory(cached) {
      this.messages = this._toHistoryMessages(cached.messages);
      this._applyMemorySnapshot(cached);
      this.restoredHistoryMessages = this.messages.length;
      this.cachedMessageCount = this.messages.length;
      this.cachedSavedAt = cached.savedAt || '';
      this.cacheWarning = cached.warning || '';
    },

    setStreamMode(value) {
      this.streamMode = value;
    },

    setVoiceEnabled(value) {
      this.voiceEnabled = TTS_ENABLED ? Boolean(value) : false;
      writeVoiceEnabledPreference(this.voiceEnabled);
    },

    setInputMode(value) {
      if (DIALOGUE_INPUT_MODES[value]) {
        this.inputMode = value;
      }
    },

    queueMessage(text, requestedInputMode = this.inputMode) {
      const limitError = inputBatchError([...this.queuedEvents.map((event) => event.content), text]);
      if (limitError) { this.error = limitError; return false; }
      const content = String(text || '').trim();
      if (!content) {
        this.error = '请输入要加入的内容。';
        return false;
      }
      if (!this.sessionId || this.historyReadOnly) {
        this.error = '请先加载角色。';
        return false;
      }
      if (!this.contextEventBatchEnabled) {
        this.error = '当前后端不支持剧情事件队列。';
        return false;
      }
      this.queuedEvents.push(createQueuedEvent(content, requestedInputMode));
      this.error = null;
      this.exportNotice = '';
      return true;
    },

    removeQueuedEvent(eventId) {
      this.queuedEvents = this.queuedEvents.filter((event) => event.id !== eventId);
    },

    clearQueuedEvents() {
      this.queuedEvents = [];
    },

    async _refreshCacheInfo(characterName = this.selectedCharacter) {
      try {
        const cache = await readHistoryCache(this.userUuid, characterName, { trackWrites: false });
        if (characterName !== this.selectedCharacter) return;
        this.cachedMessageCount = cache.messages.length;
        this.cachedSavedAt = cache.savedAt;
        if (cache.warning) this.cacheWarning = cache.warning;
      } catch (_err) {
        this.cacheWarning = '无法读取浏览器缓存，请导出历史备份。';
      }
    },

    _rememberCheckpoint(checkpoint) {
      this.contextCheckpoint = checkpoint || null;
      if (!checkpoint) return;
      const key = (item) => item.checkpoint_id || `${item.revision}:${item.created_at || ''}`;
      const index = this.contextCheckpoints.findIndex((item) => key(item) === key(checkpoint));
      if (index < 0) this.contextCheckpoints.push(checkpoint);
      else this.contextCheckpoints[index] = checkpoint;
    },

    _applyMemorySnapshot(data) {
      this.contextCheckpoints = Array.isArray(data.context_checkpoints) ? [...data.context_checkpoints] : [];
      this._rememberCheckpoint(data.context_checkpoint);
    },

    async _cacheCurrentConversation(acceptedMessages = this.messages) {
      const user = this.userUuid;
      const character = this.selectedCharacter;
      if (!user || !character || !acceptedMessages.length) return;
      try {
        const savedAt = new Date().toISOString();
        const messages = normalizeConversationRecords(acceptedMessages.map(messageToRecord));
        await dialogueHistoryCache.write(user, character, {
          version: HISTORY_SCHEMA_VERSION,
          userUuid: user, characterName: character, savedAt, messages,
          context_checkpoint: this.contextCheckpoint,
          context_checkpoints: this.contextCheckpoints,
        });
        if (character === this.selectedCharacter) {
          this.cacheWarning = '';
          this.cachedMessageCount = messages.length;
          this.cachedSavedAt = savedAt;
        }
      } catch (err) {
        if (character !== this.selectedCharacter || user !== this.userUuid) return;
        if (err.code === 'LOCAL_HISTORY_CHANGED') {
          this.historyReadOnly = true;
          this._clearVoicePollers();
          this.cacheWarning = '另一标签页已更新本机存档。可以先导出当前画面，再点「查看历史」打开最新进度。';
          return;
        }
        this.cacheWarning = '浏览器缓存未保存（可能空间不足或被禁用）。HF 重启可能丢失历史，请立即导出备份。';
      }
    },

    async _removeCurrentConversationCache() {
      try {
        for (const user of new Set([this.userUuid, localHistoryUser(this.userUuid)])) {
          await dialogueHistoryCache.remove(user, this.selectedCharacter);
        }
        await this._refreshCacheInfo();
      } catch (_err) {
        this.cacheWarning = '浏览器缓存清除失败，请检查浏览器存储权限。';
      }
    },

    async _syncContextCheckpoint() {
      if (!this.capabilities.dialogue_memory || !this.sessionId) return;
      const id = this.sessionId;
      try {
        const data = await fetchDialogueContext(id, this.userUuid);
        if (id === this.sessionId) {
          this._applyMemorySnapshot(data);
          return data;
        }
      } catch (_err) {
        // Keep the last acknowledged checkpoint when offline; validate on import.
      }
    },

    async _recoverUnacceptedInput(before, queued, text) {
      const state = await this._syncContextCheckpoint();
      // Compaction runs before appending input. Don't turn an unaccepted draft
      // into acknowledged history just because the user refreshes the browser.
      if (state && !state.busy
        && state.history_size === normalizeConversationRecords(before.map(messageToRecord)).length) {
        this._restoreUnacceptedInput(before, queued, text);
      }
    },

    _restoreUnacceptedInput(before, queued, text) {
      this.messages = before;
      this.queuedEvents = queued;
      this.failedDraft = text;
    },

    _clearVoicePollers() {
      Object.values(this.voicePollers).forEach((timerId) => clearInterval(timerId));
      this.voicePollers = {};
    },

    _startVoicePolling(message) {
      if (!message?.voice?.job_id || !this.userUuid) {
        return;
      }
      const messageId = message.id;
      const jobId = message.voice.job_id;
      if (this.voicePollers[messageId]) {
        return;
      }
      let attempts = 0;
      let inFlight = false;
      // One Fish Speech request may take up to 15 minutes, and director
      // replies can queue behind each other when backend concurrency is 1.
      const maxAttempts = 1800;
      const intervalMs = 2000;
      const poll = async () => {
        if (inFlight) {
          return;
        }
        const currentMessage = this.messages.find(
          (item) => item.id === messageId,
        );
        if (
          !currentMessage?.voice
          || currentMessage.voice.job_id !== jobId
        ) {
          clearInterval(timerId);
          delete this.voicePollers[messageId];
          return;
        }
        inFlight = true;
        attempts += 1;
        try {
          const job = await fetchTtsJob(
            jobId,
            this.userUuid,
          );
          const target = this.messages.find(
            (item) => item.id === messageId,
          );
          if (!target?.voice || target.voice.job_id !== jobId) {
            clearInterval(timerId);
            delete this.voicePollers[messageId];
            return;
          }
          target.voice = {
            ...target.voice,
            status: job.state || 'queued',
            error: job.error || '',
            audio_url: resolveAudioUrl(job.audio_url || ''),
          };
        } catch (err) {
          const target = this.messages.find(
            (item) => item.id === messageId,
          );
          if (!target?.voice || target.voice.job_id !== jobId) {
            clearInterval(timerId);
            delete this.voicePollers[messageId];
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
        const target = this.messages.find(
          (item) => item.id === messageId,
        );
        if (!target?.voice || target.voice.job_id !== jobId) {
          clearInterval(timerId);
          delete this.voicePollers[messageId];
          return;
        }
        if (
          TERMINAL_TTS_STATES.has(target.voice.status)
          || attempts >= maxAttempts
        ) {
          clearInterval(timerId);
          delete this.voicePollers[messageId];
          if (
            attempts >= maxAttempts
            && !TERMINAL_TTS_STATES.has(target.voice.status)
          ) {
            target.voice = {
              ...target.voice,
              status: 'expired',
            };
          }
          this._cacheCurrentConversation();
          return;
        }
      };

      const timerId = setInterval(poll, intervalMs);
      this.voicePollers[messageId] = timerId;
      poll();
    },

    _toHistoryMessages(records, cachedVoiceByUtterance = new Map()) {
      if (!Array.isArray(records)) {
        return [];
      }
      return records.map((record, index) => {
        const role = record.role === 'assistant' ? 'assistant' : 'user';
        const createdAt = record.timestamp || new Date().toISOString();
        const normalized = normalizeConversationRecord(record);
        if (!normalized) {
          return null;
        }
        const id = [
          'history',
          record.session_id || 'session',
          record.message_index ?? index,
          index,
        ].join('-');
        return createMessage(role, normalized.content || '', {
          id,
          createdAt,
          action: normalized.action,
          dialogue: normalized.dialogue,
          legacyReply: normalized.legacyReply,
          modelContent: normalized.modelContent,
          schemaVersion: normalized.schemaVersion,
          sourceFormat: normalized.sourceFormat,
          actor: normalized.actor,
          eventType: normalized.event_type,
          targetActorIds: normalized.target_actor_ids,
          eventSchemaVersion: normalized.event_schema_version,
          utteranceId: normalized.utteranceId,
          voice: (
            cachedVoiceByUtterance.get(normalized.utteranceId)
            || normalized.voice
          ),
          renderMode: role === 'assistant' ? 'structured' : 'structured',
          status: 'ready',
        });
      }).filter(Boolean);
    },

    async refreshHistory(characterName = this.selectedCharacter, { recoverCache = true, cached, sessionData } = {}) {
      if (!this.userUuid || !characterName) return;
      const sessionId = this.sessionId;
      const current = () => sessionId === this.sessionId && characterName === this.selectedCharacter;
      try {
        if (!cached) {
          cached = await readHistoryCache(this.userUuid, characterName);
          if (!current()) return;
          if (recoverCache) this._showCachedHistory(cached);
        }
        const data = await fetchHistory(this.userUuid, characterName, 0);
        if (!current()) return;
        this.hasRestoredArchive = Boolean(data.has_restored_archive);
        this.historyCharacters = Array.isArray(data.characters) ? data.characters : [];
        const remote = normalizeConversationRecords(data.messages);
        const local = recoverCache ? cached.messages : [];
        const shared = Math.min(remote.length, local.length);
        for (let i = 0; i < shared; i += 1) {
          if (!sameHistoryMessage(local[i], remote[i])) {
            this.historyReadOnly = true;
            this.cacheWarning = '本机和服务器有不同的对话，已打开本机版本。要按本机进度续聊，请点「导入缓存」。';
            return;
          }
        }
        if (local.length > remote.length) {
          this.historyReadOnly = true;
          await this.importConversationMessages(local, 'browser_recovery', cached.context_checkpoint, cached.context_checkpoints);
          return;
        }
        // Keep the browser's timestamps, audio references and original model
        // bytes. Use the server to fill fields absent from an older archive.
        let updated = remote.length !== local.length;
        const records = remote.map((item, index) => {
          const saved = local[index];
          if (!saved) return item;
          updated ||= Boolean((!saved.modelContent && item.modelContent) || (!saved.actor && item.actor)
            || (!saved.event_type && item.event_type) || (!saved.utteranceId && item.utteranceId)
            || (!saved.voice && item.voice) || (!saved.target_actor_ids?.length && item.target_actor_ids?.length));
          return { ...item, ...saved, actor: saved.actor || item.actor, event_type: saved.event_type || item.event_type,
            event_schema_version: saved.event_schema_version || item.event_schema_version,
            target_actor_ids: saved.target_actor_ids?.length ? saved.target_actor_ids : item.target_actor_ids,
            modelContent: saved.modelContent || item.modelContent,
            utteranceId: saved.utteranceId || item.utteranceId, voice: saved.voice || item.voice };
        });
        if (sessionData) this._applyMemorySnapshot(sessionData);
        else await this._syncContextCheckpoint();
        if (!current()) return;
        const remoteAudits = new Set(this.contextCheckpoints.map((cp) => cp.checkpoint_id));
        const missingAudits = (cached.context_checkpoints || []).filter((cp) => !remoteAudits.has(cp.checkpoint_id));
        const newerMemory = cached.context_checkpoint
          && (!this.contextCheckpoint || cached.context_checkpoint.revision > this.contextCheckpoint.revision);
        if (local.length && (newerMemory || missingAudits.length)) {
          const active = newerMemory ? cached.context_checkpoint : this.contextCheckpoint;
          const audits = [...this.contextCheckpoints, ...missingAudits];
          this.historyReadOnly = true;
          this._applyMemorySnapshot(cached);
          await this.importConversationMessages(records, 'browser_recovery', active, audits);
          return;
        }
        this.messages = this._toHistoryMessages(records);
        this.restoredHistoryMessages = this.messages.length;
        this.historyReadOnly = false;
        this.messages.forEach((message) => {
          if (
            message.voice?.job_id
            && (
              !message.voice.audio_url
              || !TERMINAL_TTS_STATES.has(message.voice.status)
            )
          ) {
            this._startVoicePolling(message);
          }
        });
        if (this.messages.length && (updated || !dialogueHistoryCache.hasRevision(this.userUuid, characterName)
          || JSON.stringify(this.contextCheckpoint) !== JSON.stringify(cached.context_checkpoint || null)
          || JSON.stringify(this.contextCheckpoints) !== JSON.stringify(cached.context_checkpoints || []))) {
          await this._cacheCurrentConversation();
        }
      } catch (err) {
        if (!current()) return;
        this.historyReadOnly = true;
        this.error = err.message || '读取历史失败。';
        if (this.messages.length) this.cacheWarning = '已打开本机存档，可查看和导出。连接恢复后点「查看历史」继续。';
      }
    },

    async clearCurrentCharacterHistory() {
      if (!this.userUuid || !this.selectedCharacter) {
        this.error = '请先选择角色。';
        return;
      }
      this.isLoading = true;
      this.error = null;
      try {
        const result = await clearHistory(this.userUuid, this.selectedCharacter);
        if (result.error) {
          this.error = result.error;
          return;
        }
        this.messages = [];
        this.queuedEvents = [];
        this.restoredHistoryMessages = 0;
        this.contextCheckpoint = null;
        this.contextCheckpoints = [];
        this.exportNotice = '';
        await this._removeCurrentConversationCache();
        await this.refreshHistory(this.selectedCharacter, { recoverCache: false });
      } catch (err) {
        this.error = err.message || '清理历史失败。';
      } finally {
        this.isLoading = false;
      }
    },

    _lastUserMessageIndex() {
      for (let index = this.messages.length - 1; index >= 0; index -= 1) {
        if (this.messages[index]?.role === 'user') {
          return index;
        }
      }
      return -1;
    },

    getLastUserMessage() {
      const index = this._lastUserMessageIndex();
      return index >= 0 ? this.messages[index] : null;
    },

    async _replaceCurrentSessionHistory(messages, source = 'regenerate') {
      if (!this.sessionId) {
        throw new Error('请先加载角色。');
      }
      const records = normalizeConversationRecords(messages.map(messageToRecord));
      const imported = await importHistory(this.sessionId, records, true, source, this.contextCheckpoint, this.contextCheckpoints);
      this._applyMemorySnapshot(imported);
      this.messages = messages;
      this.restoredHistoryMessages = this.messages.length;
      if (this.messages.length) {
        this._cacheCurrentConversation();
      } else {
        await this._removeCurrentConversationCache();
      }
    },

    async regenerateFromLastUser(editedText = '', requestedInputMode = '') {
      if (this.isLoading || this.historyReadOnly) {
        return false;
      }
      const userIndex = this._lastUserMessageIndex();
      if (userIndex < 0) {
        this.error = '没有可重生成的训练员发言。';
        return false;
      }

      const original = this.messages[userIndex];
      const text = String(editedText || original.content || '').trim();
      const limitError = inputBatchError([text]);
      if (limitError) { this.error = limitError; return false; }
      if (!text) {
        this.error = '重生成内容不能为空。';
        return false;
      }

      this.error = null;
      this.exportNotice = '';
      const keptMessages = this.messages.slice(0, userIndex);

      // Hold the lock across both history replacement and generation. Locking
      // only in sendMessage leaves an await-sized double-click window.
      this.isLoading = true;
      try {
        // Don't truncate the last reply if generation is already cooling down.
        rateLimits.check('/history/import');
        rateLimits.check('/chat_stream');
        await this._replaceCurrentSessionHistory(keptMessages, 'regenerate_last_user');
        this.queuedEvents = [];
        await this._sendMessage(text, requestedInputMode || original.inputMode || this.inputMode);
        return !this.error;
      } catch (err) {
        this.error = err.message || '同步重生成上下文失败。';
        this.failedDraft = text;
        return false;
      } finally {
        this.isLoading = false;
      }
    },

    async sendMessage(text, requestedInputMode = this.inputMode) {
      if (this.isLoading || this.historyReadOnly) return false;
      this.isLoading = true;
      try {
        return await this._sendMessage(text, requestedInputMode);
      } finally {
        this.isLoading = false;
      }
    },

    async _sendMessage(text, requestedInputMode) {
      const content = String(text || '').trim();
      const pendingEvents = this.dialogueEventsEnabled
        ? [...this.queuedEvents]
        : [];
      const limitError = inputBatchError([...pendingEvents.map((event) => event.content), ...(text ? [text] : [])]);
      if (limitError) { this.error = limitError; this.failedDraft = String(text || ''); return false; }
      if (!content && !pendingEvents.length) {
        this.error = '请输入内容。';
        return;
      }
      if (!this.sessionId) {
        this.error = '请先加载角色。';
        return;
      }

      let finalText = content;
      let dialogueEvent = null;
      const messagesBefore = [...this.messages];
      this.failedDraft = '';
      if (this.dialogueEventsEnabled) {
        const outgoingEvents = [...pendingEvents];
        if (content) {
          outgoingEvents.push(createQueuedEvent(content, requestedInputMode));
        }
        const finalEvent = outgoingEvents[outgoingEvents.length - 1];
        const contextEvents = outgoingEvents.slice(0, -1);
        finalText = finalEvent.content;
        dialogueEvent = {
          inputMode: finalEvent.inputMode,
          speaker: finalEvent.speaker,
          event_type: finalEvent.event_type,
          target_actor_ids: finalEvent.target_actor_ids,
          context_events: contextEvents.map(queuedEventToRequest),
        };
        outgoingEvents.forEach((event) => {
          this.messages.push(createMessage('user', event.content, {
            actor: event.speaker,
            eventType: event.event_type,
            targetActorIds: event.target_actor_ids,
            eventSchemaVersion: EVENT_SCHEMA_VERSION,
            inputMode: event.inputMode,
          }));
        });
        this.queuedEvents = [];
      } else {
        this.messages.push(createMessage('user', content));
      }
      this.error = null;
      this.exportNotice = '';

      if (this.streamMode) {
        const assistantMessage = createMessage('assistant', '', {
          status: 'streaming',
          renderMode: 'raw',
        });
        this.messages.push(assistantMessage);
        this.currentAssistantId = assistantMessage.id;
        let rateLimited = false;

        try {
          await chatStream(
            this.sessionId,
            finalText,
            TTS_ENABLED && this.voiceEnabled,
            (event) => {
              const { type, data } = event;
              if (type === 'context_status') {
                const label = data.stage === 'shrinking' ? '摘要超出预算，正在精简'
                  : data.reused ? '已复用完成的历史分段' : '正在整理较早历史';
                this.compactionStatus = data.phase === 'compacting'
                  ? `${label}${data.chunks ? `（${data.chunk}/${data.chunks}）` : ''}，请稍候…` : '';
                if (data.phase === 'compacted') {
                  this._rememberCheckpoint(data.checkpoint);
                  this._cacheCurrentConversation(messagesBefore);
                }
                return;
              }
              if (!this.currentAssistantId) {
                return;
              }
              const target = this.messages.find((msg) => msg.id === this.currentAssistantId);
              if (!target) {
                return;
              }

              if (type === 'token') {
                target.content += data || '';
              } else if (type === 'structured_reply') {
                if ('context_checkpoint' in data) this._rememberCheckpoint(data.context_checkpoint);
                const structured = normalizeConversationRecord(data?.message || {
                  role: 'assistant',
                  content: data?.dialogue || data?.reply || '',
                  action: data?.action,
                  dialogue: data?.dialogue,
                  sourceFormat: data?.message?.source_format || 'json_v2',
                });
                target.content = structured?.content || data?.dialogue || data?.reply || '';
                target.action = structured?.action || data?.action || '无';
                target.dialogue = structured?.dialogue || data?.dialogue || target.content;
                target.legacyReply = data?.reply || structured?.legacyReply || '';
                target.schemaVersion = structured?.schemaVersion || HISTORY_SCHEMA_VERSION;
                target.sourceFormat = structured?.sourceFormat || 'json_v2';
                target.modelContent = structured?.modelContent || '';
                target.actor = structured?.actor || null;
                target.eventType = structured?.event_type || '';
                target.targetActorIds = structured?.target_actor_ids || [];
                target.eventSchemaVersion = structured?.event_schema_version || undefined;
                target.inputMode = inputModeFromEvent(target.actor, target.eventType);
                target.utteranceId = data?.utterance_id || structured?.utteranceId || '';
                target.renderMode = 'structured';
              } else if (type === 'voice_pending' && TTS_ENABLED) {
                target.voice = normalizeVoiceReference(data);
                target.utteranceId = (
                  target.utteranceId
                  || data?.utterance_id
                  || ''
                );
                if (target.voice) {
                  this._startVoicePolling(target);
                  this._cacheCurrentConversation();
                }
              } else if (type === 'done') {
                this.compactionStatus = '';
                target.renderMode = 'structured';
                target.status = 'ready';
              } else if (type === 'error') {
                this.compactionStatus = '';
                this.error = data || '流式对话发生错误。';
                target.status = 'ready';
              }
            },
            dialogueEvent,
          );
        } catch (err) {
          this.error = err.message || '对话失败。';
          rateLimited = err.status === 429;
        } finally {
          this.compactionStatus = '';
          if (rateLimited) this._restoreUnacceptedInput(messagesBefore, pendingEvents, content);
          else if (this.error) await this._recoverUnacceptedInput(messagesBefore, pendingEvents, content);
          await this._cacheCurrentConversation();
        }
      } else {
        try {
          const data = await chatOnce(
            this.sessionId,
            finalText,
            TTS_ENABLED && this.voiceEnabled,
            dialogueEvent,
          );
          if (data.error) {
            this.error = data.error;
          } else {
            if ('context_checkpoint' in data) this._rememberCheckpoint(data.context_checkpoint);
            const structured = normalizeConversationRecord(data.message || {
              role: 'assistant',
              content: data.dialogue || data.reply || '',
              action: data.action,
              dialogue: data.dialogue,
              sourceFormat: data.message?.source_format || 'json_v2',
            });
            const assistantMessage = createMessage('assistant', structured?.content || data.dialogue || data.reply || '', {
              action: structured?.action || data.action || '无',
              dialogue: structured?.dialogue || data.dialogue || data.reply || '',
              legacyReply: data.reply || structured?.legacyReply || '',
              schemaVersion: structured?.schemaVersion || HISTORY_SCHEMA_VERSION,
              sourceFormat: structured?.sourceFormat || 'json_v2',
              modelContent: structured?.modelContent || '',
              actor: structured?.actor,
              eventType: structured?.event_type,
              targetActorIds: structured?.target_actor_ids,
              eventSchemaVersion: structured?.event_schema_version,
              utteranceId: data.utterance_id || structured?.utteranceId,
              renderMode: 'structured',
            });
            if (TTS_ENABLED && data.voice) {
              assistantMessage.voice = normalizeVoiceReference(data.voice);
            }
            this.messages.push(assistantMessage);
            if (
              assistantMessage.voice?.job_id
              && (
                !assistantMessage.voice.audio_url
                || !TERMINAL_TTS_STATES.has(assistantMessage.voice.status)
              )
            ) {
              this._startVoicePolling(assistantMessage);
            }
          }
        } catch (err) {
          this.error = err.message || '对话失败。';
          if (err.status === 429) this._restoreUnacceptedInput(messagesBefore, pendingEvents, content);
          else await this._recoverUnacceptedInput(messagesBefore, pendingEvents, content);
          await this._cacheCurrentConversation();
        }
      }
    },

    clearMessages() {
      this.messages = [];
      this.queuedEvents = [];
      this._clearVoicePollers();
    },

    async importConversationMessages(records, source = 'manual', checkpoint = null, checkpoints = null) {
      this.error = null;
      this.exportNotice = '';
      if (!this.selectedCharacter || !this.sessionId) {
        this.error = '请先加载角色。';
        return false;
      }

      let normalizedRecords;
      try {
        assertHistorySize(records, checkpoint, checkpoints);
        normalizedRecords = normalizeConversationRecords(records);
        assertHistorySize(normalizedRecords, checkpoint, checkpoints);
      } catch (err) {
        this.error = err.message;
        return false;
      }
      if (!normalizedRecords.length) {
        this.exportNotice = '未找到可导入的对话消息。';
        return false;
      }
      let backendSynced = false;
      let memory = { context_checkpoint: checkpoint, context_checkpoints: checkpoints };
      const sessionId = this.sessionId;
      try {
        const result = await importHistory(sessionId, normalizedRecords, true, source, checkpoint, checkpoints);
        if (sessionId !== this.sessionId) return false;
        memory = result;
        backendSynced = true;
      } catch (err) {
        if (sessionId !== this.sessionId) return false;
        if (source === 'browser_recovery') {
          this.historyReadOnly = true;
          this.error = err.message;
          this.cacheWarning = err.status === 409
            ? '服务器记录已更改，已保留本机对话。重新查看历史，或确认「导入缓存」以本机进度续聊。'
            : '本机存档可查看和导出。连接恢复后点「查看历史」重试。';
          return false;
        }
        if (err.code === 'INPUT_LIMIT' || [400, 401, 403, 409, 413, 422, 429].includes(err.status)) {
          this.error = `历史未导入，当前历史和缓存已保留：${err.message}`;
          return false;
        }
        this.error = `已导入到浏览器缓存，但同步后端失败，后续 LLM 不会使用这份历史：${err.message || err}`;
      }

      this.queuedEvents = [];
      this.historyReadOnly = !backendSynced;
      this._applyMemorySnapshot(memory);

      this.messages = normalizedRecords.map((record, index) => createMessage(record.role, record.content, {
        id: `import-${Date.now()}-${index}`,
        createdAt: record.timestamp,
        action: record.action,
        dialogue: record.dialogue,
        legacyReply: record.legacyReply,
        modelContent: record.modelContent,
        schemaVersion: record.schemaVersion,
        sourceFormat: record.sourceFormat,
        actor: record.actor,
        eventType: record.event_type,
        targetActorIds: record.target_actor_ids,
        eventSchemaVersion: record.event_schema_version,
        utteranceId: record.utteranceId,
        voice: record.voice,
        renderMode: 'structured',
        status: 'ready',
      }));
      this.restoredHistoryMessages = this.messages.length;
      await this._cacheCurrentConversation();
      if (backendSynced) {
        this.exportNotice = `已导入 ${this.messages.length} 条历史，并同步到当前会话上下文。`;
      }
      return backendSynced;
    },

    async importFromBrowserCache() {
      if (this.isLoading) return false;
      this.isLoading = true;
      this.error = null;
      this.exportNotice = '';
      try {
        const cache = await readHistoryCache(this.userUuid, this.selectedCharacter);
        if (!cache.messages.length) {
          this.exportNotice = '当前角色没有可导入的浏览器缓存。';
          return false;
        }
        return await this.importConversationMessages(cache.messages, 'browser_cache', cache.context_checkpoint, cache.context_checkpoints);
      } finally {
        this.isLoading = false;
      }
    },

    async importConversationFile(file) {
      this.error = null;
      this.exportNotice = '';
      if (!file || this.isLoading) {
        return false;
      }

      this.isLoading = true;
      try {
        assertHistoryFileSize(file);
        const text = await file.text();
        const records = parseImportedConversationText(text);
        const memory = restoreLocalOwner({ context_checkpoint: records.contextCheckpoint,
          context_checkpoints: records.contextCheckpoints }, this.userUuid, records.archiveOwner);
        return await this.importConversationMessages(records, `file:${file.name || 'history'}`, memory.context_checkpoint, memory.context_checkpoints);
      } catch (err) {
        this.error = err.message || '导入历史文件失败。';
        return false;
      } finally {
        this.isLoading = false;
      }
    },

    async downloadLegacyConversation(source) {
      const character = this.selectedCharacter;
      if (!character || (source === 'browser' && !this.legacyBrowserUuid)) return;
      try {
        const archive = source === 'browser'
          ? await dialogueHistoryCache.read(this.userUuid, character, this.legacyBrowserUuid, { originalOnly: true })
          : await fetchHistory(this.userUuid, character, 0, true);
        if (!archive.messages?.length) {
          this.exportNotice = '这份旧存档里没有该角色的对话。';
          return;
        }
        const payload = { ...archive, app: 'umamusume-agent', character,
          user_uuid: archive.user_uuid || archive.userUuid || this.legacyBrowserUuid || this.userUuid };
        downloadTextFile(`${sanitizeFilenamePart(character)}-旧存档.json`, JSON.stringify(payload, null, 2), 'application/json;charset=utf-8');
        this.exportNotice = '已导出升级前的对话。';
      } catch (error) {
        this.error = error.message || '读取旧存档失败。';
      }
    },

    buildConversationJsonPayload() {
      const characterName = this.selectedCharacter || '未选择角色';
      return {
        schema_version: HISTORY_SCHEMA_VERSION,
        ...(this.messages.some((message) => message.eventSchemaVersion) ? {
          event_schema_version: EVENT_SCHEMA_VERSION,
        } : {}),
        app: 'umamusume-agent',
        character: characterName,
        user_uuid: this.userUuid,
        exported_at: new Date().toISOString(),
        context_checkpoint: this.contextCheckpoint,
        context_checkpoints: this.contextCheckpoints,
        messages: normalizeConversationRecords(this.messages.map(messageToRecord)),
      };
    },

    buildConversationJson() {
      return `${JSON.stringify(this.buildConversationJsonPayload(), null, 2)}\n`;
    },

    buildConversationMarkdown() {
      const characterName = this.selectedCharacter || '未选择角色';
      const payload = this.buildConversationJsonPayload();
      const lines = [
        `# ${characterName} 对话记录`,
        '',
        `- schema_version: ${HISTORY_SCHEMA_VERSION}`,
        `- exported_at: ${payload.exported_at}`,
        `- 角色：${characterName}`,
        `- 消息数：${this.messages.length}`,
        '',
        '## 对话',
        '',
      ];

      this.messages.forEach((message, index) => {
        const speaker = message.actor?.display_name
          || (message.role === 'assistant' ? characterName : '训练员');
        const eventLabel = message.eventType
          ? ` · ${DIALOGUE_INPUT_MODES[message.inputMode]?.shortLabel || message.eventType}`
          : '';
        const status = message.status === 'streaming' ? '（生成中）' : '';
        lines.push(`### ${index + 1}. ${speaker}${eventLabel}${status}`);
        lines.push('');
        if (message.role === 'assistant') {
          const action = String(message.action || '').trim();
          const dialogue = String(message.dialogue || message.content || '').trim();
          if (action && action !== '无') {
            lines.push(`> 动作：${action}`);
            lines.push('');
          }
          lines.push(normalizeMarkdownText(dialogue));
        } else {
          lines.push(normalizeMarkdownText(message.content));
        }
        lines.push('');
      });

      lines.push('## JSON');
      lines.push('');
      lines.push('```json');
      lines.push(JSON.stringify(payload, null, 2));
      lines.push('```');
      lines.push('');

      return lines.join('\n').replace(/\n{3,}/g, '\n\n').trimEnd() + '\n';
    },

    async copyConversationJson() {
      this.error = null;
      this.exportNotice = '';
      if (!this.messages.length) {
        this.exportNotice = '当前没有可复制的对话。';
        return false;
      }

      try {
        await writeTextToClipboard(this.buildConversationJson());
        this.exportNotice = '已复制 JSON 到剪贴板。';
        return true;
      } catch (err) {
        this.error = err.message || '复制 JSON 失败。';
        return false;
      }
    },

    async copyConversationMarkdown() {
      this.error = null;
      this.exportNotice = '';
      if (!this.messages.length) {
        this.exportNotice = '当前没有可复制的对话。';
        return false;
      }

      try {
        await writeTextToClipboard(this.buildConversationMarkdown());
        this.exportNotice = '已复制 Markdown 到剪贴板。';
        return true;
      } catch (err) {
        this.error = err.message || '复制 Markdown 失败。';
        return false;
      }
    },

    downloadConversationJson() {
      this.error = null;
      this.exportNotice = '';
      if (!this.messages.length) {
        this.exportNotice = '当前没有可下载的对话。';
        return false;
      }

      try {
        const filenameBase = sanitizeFilenamePart(this.selectedCharacter || 'umamusume-dialogue');
        const filename = `${filenameBase}-${markdownTimestamp()}.json`;
        downloadTextFile(filename, this.buildConversationJson(), 'application/json;charset=utf-8');
        this.exportNotice = `已下载 ${filename}。`;
        return true;
      } catch (err) {
        this.error = err.message || '下载 JSON 失败。';
        return false;
      }
    },

    downloadConversationMarkdown() {
      this.error = null;
      this.exportNotice = '';
      if (!this.messages.length) {
        this.exportNotice = '当前没有可下载的对话。';
        return false;
      }

      try {
        const filenameBase = sanitizeFilenamePart(this.selectedCharacter || 'umamusume-dialogue');
        const filename = `${filenameBase}-${markdownTimestamp()}.md`;
        downloadTextFile(filename, this.buildConversationMarkdown(), 'text/markdown;charset=utf-8');
        this.exportNotice = `已下载 ${filename}。`;
        return true;
      } catch (err) {
        this.error = err.message || '下载 Markdown 失败。';
        return false;
      }
    },
  },
});

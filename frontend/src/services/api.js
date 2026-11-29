// frontend/src/services/api.js
import axios from 'axios';
import { assertHistorySize, assertHistoryPayloadSize } from './inputLimits';
import { rateLimits } from './rateLimit';
import { browserIdentity } from './browserIdentity';

export const API_BASE_URL = (import.meta.env.VITE_API_BASE_URL || 'http://127.0.0.1:1111').replace(/\/+$/, '');
export const API_ACCESS_KEY = import.meta.env.VITE_API_ACCESS_KEY || '';

export const getBrowserUserUuid = async () => (await browserIdentity(API_BASE_URL)).userUuid;
const sharedHeaders = API_ACCESS_KEY ? { 'X-API-Key': API_ACCESS_KEY } : {};
const publicPaths = new Set(['/characters', '/capabilities', '/director/templates']);
let capabilitiesRequest;
let supportsOwnerToken = false;

async function buildAuthHeaders() {
  if (!supportsOwnerToken) {
    try {
      await fetchCapabilities();
    } catch (error) {
      if (![404, 405].includes(error.status)) throw error;
    }
    if (!supportsOwnerToken) {
      throw Object.assign(new Error('后端尚未启用浏览器身份验证，请先更新后端。'), { code: 'OWNER_PROTOCOL' });
    }
  }
  return { ...sharedHeaders, 'X-User-Token': (await browserIdentity(API_BASE_URL)).token };
}

const apiClient = axios.create({
  baseURL: API_BASE_URL,
  timeout: 600000,
  headers: { 'Content-Type': 'application/json' },
});

apiClient.interceptors.request.use(async (request) => {
  rateLimits.check(request.url);
  Object.assign(request.headers, publicPaths.has(request.url) ? sharedHeaders : await buildAuthHeaders());
  return request;
});
apiClient.interceptors.response.use((response) => response, (error) => {
  if (error.response?.status === 429) {
    const { data, headers } = error.response;
    throw rateLimits.record(error.config?.url || '/', headers?.['retry-after'], data?.retry_after, data?.limit_scope);
  }
  throw error;
});

const errorDetail = (detail) => (Array.isArray(detail)
  ? detail.map((item) => item.msg || String(item)).join('；') : String(detail || 'Unknown error'));

const parseError = (error) => {
  if (['INPUT_LIMIT', 'RATE_LIMIT', 'OWNER_PROTOCOL'].includes(error.code) || (!error.response && error.status)) return error;
  if (error.response) {
    const parsed = new Error(`Server Error: ${error.response.status} - ${errorDetail(error.response.data?.detail)}`);
    parsed.status = error.response.status;
    return parsed;
  }
  if (error.request) {
    return new Error('Network Error: No response received from server.');
  }
  return new Error(`Request Error: ${error.message}`);
};

async function checkStreamResponse(response, url) {
  if (response.ok) return;
  const text = await response.text();
  let data;
  try { data = JSON.parse(text); } catch (_) { data = {}; }
  if (response.status === 429) {
    throw rateLimits.record(url, response.headers.get('Retry-After'), data?.retry_after, data?.limit_scope);
  }
  throw Object.assign(new Error(`Server Error: ${response.status} - ${errorDetail(data?.detail || text)}`), { status: response.status });
}

export const fetchCharacters = async () => {
  try {
    const response = await apiClient.get('/characters');
    return response.data || {};
  } catch (error) {
    throw parseError(error);
  }
};

export const loadCharacter = async (characterName, forceRebuild = false, userUuid = '') => {
  try {
    const response = await apiClient.post('/load_character', {
      character_name: characterName,
      force_rebuild: forceRebuild,
      user_uuid: userUuid || undefined,
    });
    return response.data || {};
  } catch (error) {
    throw parseError(error);
  }
};

export const fetchCapabilities = () => {
  if (!capabilitiesRequest) {
    capabilitiesRequest = apiClient.get('/capabilities').then(({ data }) => {
      supportsOwnerToken = data?.browser_owner_token === 1;
      return data || {};
    }).catch((error) => { throw parseError(error); }).finally(() => { capabilitiesRequest = null; });
  }
  return capabilitiesRequest;
};

export const fetchRecentLlmUsage = async (userUuid) => {
  try {
    const response = await apiClient.get('/usage/recent', {
      params: { user_uuid: userUuid },
    });
    return response.data || {};
  } catch (error) {
    throw parseError(error);
  }
};

export const fetchTtsJob = async (jobId, userUuid) => {
  try {
    const response = await apiClient.get(
      `/tts/jobs/${encodeURIComponent(jobId)}`,
      { params: { user_uuid: userUuid } },
    );
    return response.data || {};
  } catch (error) {
    throw parseError(error);
  }
};

export const fetchJobAudio = async (jobId, signal) => {
  try {
    const response = await apiClient.get(`/tts/jobs/${encodeURIComponent(jobId)}/audio`, { responseType: 'blob', signal });
    return response.data;
  } catch (error) {
    throw parseError(error);
  }
};

export const cancelTtsJob = async (jobId, userUuid) => {
  try {
    const response = await apiClient.delete(
      `/tts/jobs/${encodeURIComponent(jobId)}`,
      { params: { user_uuid: userUuid } },
    );
    return response.data || {};
  } catch (error) {
    throw parseError(error);
  }
};

const buildDialogueEventFields = (dialogueEvent) => {
  if (!dialogueEvent) {
    return {};
  }
  return {
    speaker: dialogueEvent.speaker || undefined,
    event_type: dialogueEvent.event_type || undefined,
    target_actor_ids: dialogueEvent.target_actor_ids || undefined,
    context_events: dialogueEvent.context_events?.length
      ? dialogueEvent.context_events
      : undefined,
  };
};

export const chatOnce = async (sessionId, message, generateVoice = false, dialogueEvent = null) => {
  try {
    const response = await apiClient.post('/chat', {
      session_id: sessionId,
      message,
      generate_voice: generateVoice,
      ...buildDialogueEventFields(dialogueEvent),
    }, { timeout: 0 }); // Long compaction has server-side per-attempt deadlines.
    return response.data || {};
  } catch (error) {
    throw parseError(error);
  }
};

const emitEvent = (onEvent, type, data) => {
  if (!onEvent) {
    return;
  }
  onEvent({ type, data });
};

export const chatStream = async (
  sessionId,
  message,
  generateVoice = false,
  onEvent,
  dialogueEvent = null,
) => {
  try {
    const url = `${API_BASE_URL}/chat_stream`;
    rateLimits.check(url);
    const response = await fetch(url, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', ...await buildAuthHeaders() },
      body: JSON.stringify({
        session_id: sessionId,
        message,
        generate_voice: generateVoice,
        ...buildDialogueEventFields(dialogueEvent),
      }),
    });

    await checkStreamResponse(response, url);

    const reader = response.body.getReader();
    const decoder = new TextDecoder();
    let buffer = '';
    let eventName = null;
    let dataLines = [];
    let doneSeen = false;

    const flushEvent = () => {
      if (!dataLines.length) {
        eventName = null;
        return;
      }
      const data = dataLines.join('\n');
      const type = eventName || 'token';
      if (type === 'voice_pending' || type === 'structured_reply' || type === 'context_status') {
        try {
          emitEvent(onEvent, type, JSON.parse(data));
        } catch (err) {
          emitEvent(onEvent, 'error', `${type} decode failed: ${data}`);
        }
      } else {
        emitEvent(onEvent, type, data);
      }
      if (type === 'done' || type === 'error') {
        doneSeen = true;
      }
      eventName = null;
      dataLines = [];
    };

    while (true) {
      const { done, value } = await reader.read();
      if (done) {
        break;
      }
      buffer += decoder.decode(value, { stream: true });
      const lines = buffer.split('\n');
      buffer = lines.pop() || '';

      for (const rawLine of lines) {
        const line = rawLine.replace(/\r$/, '');
        if (!line) {
          flushEvent();
          continue;
        }
        if (line.startsWith(':')) {
          continue;
        }
        if (line.startsWith('event:')) {
          eventName = line.slice(6).trim();
          continue;
        }
        if (line.startsWith('data:')) {
          dataLines.push(line.slice(5).trimStart());
        }
      }
    }

    if (buffer.trim()) {
      dataLines.push(buffer.trim());
      flushEvent();
    }

    if (!doneSeen) {
      emitEvent(onEvent, 'error', '连接在完成前中断，请检查历史后重试。');
    }
  } catch (error) {
    emitEvent(onEvent, 'error', error.message || 'Stream error occurred');
    throw error;
  }
};

export const fetchHistory = async (userUuid, characterName = '', limit = 200, restoredOnly = false) => {
  try {
    const response = await apiClient.get('/history', {
      params: {
        user_uuid: userUuid,
        character_name: characterName || undefined,
        limit,
        ...(restoredOnly ? { restored_only: true } : {}),
      },
    });
    return response.data || {};
  } catch (error) {
    throw parseError(error);
  }
};

export const fetchDialogueContext = async (sessionId, userUuid) => {
  const response = await apiClient.get(`/session/${encodeURIComponent(sessionId)}/context`, {
    params: { user_uuid: userUuid },
  });
  return response.data || {};
};

export const importHistory = async (sessionId, messages, replaceCurrent = true, source = 'manual', checkpoint = null, checkpoints = null) => {
  try {
    assertHistorySize(messages, checkpoint, checkpoints);
    const payload = {
      session_id: sessionId,
      messages,
      replace_current: replaceCurrent,
      source,
      context_checkpoint: checkpoint,
      context_checkpoints: checkpoints,
    };
    assertHistoryPayloadSize(payload);
    const response = await apiClient.post('/history/import', payload);
    return response.data || {};
  } catch (error) {
    throw parseError(error);
  }
};

export const clearHistory = async (userUuid, characterName) => {
  try {
    const response = await apiClient.delete('/history', {
      params: {
        user_uuid: userUuid,
        character_name: characterName,
      },
    });
    return response.data || {};
  } catch (error) {
    throw parseError(error);
  }
};

export const fetchDirectorTemplates = async () => {
  try {
    const response = await apiClient.get('/director/templates');
    return response.data || {};
  } catch (error) {
    throw parseError(error);
  }
};

export const createDirectorSession = async (
  templateId,
  characterNames,
  userUuid = '',
  customScene = null,
  storyOutline = '',
) => {
  try {
    const response = await apiClient.post('/director/sessions', {
      template_id: templateId || undefined,
      custom_scene: customScene || undefined,
      story_outline: storyOutline || '',
      character_names: characterNames,
      user_uuid: userUuid || undefined,
    });
    return response.data || {};
  } catch (error) {
    throw parseError(error);
  }
};

export const deleteDirectorSession = async (sessionId, userUuid) => {
  try {
    const response = await apiClient.delete(
      `/director/sessions/${encodeURIComponent(sessionId)}`,
      { params: { user_uuid: userUuid } },
    );
    return response.data || {};
  } catch (error) {
    throw parseError(error);
  }
};

export const regenerateDirectorReply = async (
  sessionId,
  eventId,
  userUuid,
  generateVoice,
) => {
  try {
    const response = await apiClient.post(
      `/director/sessions/${encodeURIComponent(sessionId)}/events/${encodeURIComponent(eventId)}/regenerate`,
      {
        user_uuid: userUuid,
        generate_voice: Boolean(generateVoice),
      },
    );
    return response.data || {};
  } catch (error) {
    throw parseError(error);
  }
};

export const fetchDirectorSession = async (sessionId, userUuid) => {
  try {
    const response = await apiClient.get(
      `/director/sessions/${encodeURIComponent(sessionId)}`,
      { params: { user_uuid: userUuid } },
    );
    return response.data || {};
  } catch (error) {
    throw parseError(error);
  }
};

export const recoverDirectorSession = async (snapshot, userUuid) => {
  try {
    assertHistorySize(snapshot.events || [], snapshot.context_checkpoint, snapshot.context_checkpoints, { scene: true });
    const payload = {
      user_uuid: userUuid,
      snapshot,
    };
    assertHistoryPayloadSize(payload);
    const response = await apiClient.post('/director/sessions/recover', payload);
    return response.data || {};
  } catch (error) {
    throw parseError(error);
  }
};

export const fetchDirectorHistory = async (userUuid, limit = 50) => {
  try {
    const response = await apiClient.get('/director/history', {
      params: { user_uuid: userUuid, limit },
    });
    return response.data || {};
  } catch (error) {
    throw parseError(error);
  }
};

export const resumeDirectorHistory = async (sessionId, userUuid) => {
  try {
    const response = await apiClient.post(
      `/director/history/${encodeURIComponent(sessionId)}/resume`,
      { user_uuid: userUuid },
    );
    return response.data || {};
  } catch (error) {
    throw parseError(error);
  }
};

export const deleteDirectorHistory = async (sessionId, userUuid) => {
  try {
    const response = await apiClient.delete(
      `/director/history/${encodeURIComponent(sessionId)}`,
      { params: { user_uuid: userUuid } },
    );
    return response.data || {};
  } catch (error) {
    throw parseError(error);
  }
};

export const directorTurnStream = async (
  sessionId,
  events,
  userUuid,
  generateVoice,
  onEvent,
) => {
  try {
    const url = `${API_BASE_URL}/director/turn_stream`;
    rateLimits.check(url);
    const response = await fetch(url, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', ...await buildAuthHeaders() },
      body: JSON.stringify({
        session_id: sessionId,
        user_uuid: userUuid,
        events,
        generate_voice: Boolean(generateVoice),
      }),
    });
    await checkStreamResponse(response, url);

    const reader = response.body.getReader();
    const decoder = new TextDecoder();
    let buffer = '';
    let eventName = null;
    let dataLines = [];
    let receivedDone = false;
    let receivedError = false;

    const flushEvent = () => {
      if (!dataLines.length) {
        eventName = null;
        return;
      }
      const type = eventName || 'scene_event';
      const rawData = dataLines.join('\n');
      try {
        const data = JSON.parse(rawData);
        if (type === 'done') receivedDone = true;
        if (type === 'error') receivedError = true;
        emitEvent(onEvent, type, data);
      } catch (_err) {
        receivedError = true;
        emitEvent(onEvent, 'error', { detail: `${type} decode failed` });
      }
      eventName = null;
      dataLines = [];
    };

    while (true) {
      const { done, value } = await reader.read();
      if (done) {
        break;
      }
      buffer += decoder.decode(value, { stream: true });
      const lines = buffer.split('\n');
      buffer = lines.pop() || '';
      lines.forEach((rawLine) => {
        const line = rawLine.replace(/\r$/, '');
        if (!line) {
          flushEvent();
        } else if (line.startsWith('event:')) {
          eventName = line.slice(6).trim();
        } else if (line.startsWith('data:')) {
          dataLines.push(line.slice(5).trimStart());
        }
      });
    }
    if (buffer.trim()) {
      dataLines.push(buffer.trim());
    }
    flushEvent();
    if (!receivedDone && !receivedError) {
      throw new Error('场景连接在完成前中断，请检查历史后重试。');
    }
  } catch (error) {
    emitEvent(onEvent, 'error', { detail: error.message || 'Director stream error' });
    throw error;
  }
};

<!-- frontend/src/App.vue -->
<script setup>
import {
  ref,
  computed,
  onMounted,
  nextTick,
  watch,
} from 'vue';
import DirectorMode from '@/components/DirectorMode.vue';
import { hasLocalDirectorHistory } from '@/stores/directorStore';
import JobAudioButton from '@/components/JobAudioButton.vue';
import MemoryCheckpoint from '@/components/MemoryCheckpoint.vue';
import RateLimitNotice from '@/components/RateLimitNotice.vue';
import { buildMemoryTimeline } from '@/services/memoryTimeline';
import { fetchRecentLlmUsage } from '@/services/api';
import { sceneHistoryCache } from '@/services/historyCache';
import { localHistoryUser } from '@/services/browserIdentity';
import { DIALOGUE_INPUT_MODES, useChatStore } from '@/stores/chatStore';
import { MAX_INPUT_CHARS, characterCount, inputBatchError } from '@/services/inputLimits';

const chatStore = useChatStore();
const ttsEnabled = import.meta.env.VITE_ENABLE_TTS === 'true';
const APP_MODE_STORAGE_KEY = 'umamusume_app_mode_v1';

const messageInput = ref('');
const messageInputRef = ref(null);
const isEditingLastUser = ref(false);
const isComposingMessage = ref(false);
const characterFilter = ref('');
const promptOpen = ref(true);
const historyFileInput = ref(null);
const appMode = ref('dialogue');
const llmUsage = ref(null);
const llmUsageLoading = ref(false);

watch(appMode, (value) => {
  localStorage.setItem(APP_MODE_STORAGE_KEY, value);
});

const characters = computed(() => chatStore.characters);
const userUuid = computed(() => chatStore.userUuid);
const selectedCharacter = computed(() => chatStore.selectedCharacter);
const systemPrompt = computed(() => chatStore.systemPrompt);
const voicePreviewUrl = computed(() => chatStore.voicePreviewUrl);
const restoredHistoryMessages = computed(() => chatStore.restoredHistoryMessages);
const messages = computed(() => chatStore.messages);
const conversationRows = computed(() => buildMemoryTimeline(messages.value, chatStore.contextCheckpoints));
const queuedEvents = computed(() => chatStore.queuedEvents);
const inputContents = computed(() => [
  ...(isEditingLastUser.value ? [] : queuedEvents.value.map((event) => event.content)),
  ...(messageInput.value ? [messageInput.value] : []),
]);
const inputChars = computed(() => inputContents.value.reduce((sum, text) => sum + characterCount(text), 0));
const inputSizeError = computed(() => inputBatchError(inputContents.value));
const isLoading = computed(() => chatStore.isLoading);
const error = computed(() => chatStore.error);
const exportNotice = computed(() => chatStore.exportNotice);
const streamMode = computed(() => chatStore.streamMode);
const voiceEnabled = computed(() => chatStore.voiceEnabled);
const dialogueEventsEnabled = computed(() => chatStore.dialogueEventsEnabled);
const contextEventBatchEnabled = computed(() => chatStore.contextEventBatchEnabled);
const hasIndexedScenes = ref(false);
watch(userUuid, async (user) => {
  const ids = user ? await sceneHistoryCache.list(user, localHistoryUser(user)) : [];
  if (user === userUuid.value) hasIndexedScenes.value = ids.length > 0;
}, { immediate: true });
const directorEnabled = computed(() => Number(chatStore.capabilities?.director_mode || 0) >= 1
  || hasLocalDirectorHistory(userUuid.value) || hasIndexedScenes.value);
watch(directorEnabled, (enabled) => {
  if (enabled && localStorage.getItem(APP_MODE_STORAGE_KEY) === 'director') appMode.value = 'director';
}, { immediate: true });
const directorMaxParticipants = computed(() => Number(
  chatStore.capabilities?.director_max_participants || 3,
));
const directorMaxSpeakers = computed(() => Number(
  chatStore.capabilities?.director_max_speakers_per_turn || 2,
));
const llmUsageEnabled = computed(() => (
  Number(chatStore.capabilities?.deepseek_usage || 0) >= 1
));
const latestLlmOperation = computed(() => (
  llmUsage.value?.recent_operations?.[0] || null
));
const inputMode = computed(() => chatStore.inputMode);
const inputModeOptions = Object.entries(DIALOGUE_INPUT_MODES).map(([value, preset]) => ({
  value,
  ...preset,
}));
const activeInputPreset = computed(() => (
  DIALOGUE_INPUT_MODES[inputMode.value] || DIALOGUE_INPUT_MODES.dialogue
));
const canExportConversation = computed(() => Boolean(selectedCharacter.value && messages.value.length
  && (!isLoading.value || chatStore.isSelecting)));
const canWriteConversation = computed(() => Boolean(chatStore.sessionId && !chatStore.historyReadOnly && !isLoading.value));
const cachedMessageCount = computed(() => chatStore.cachedMessageCount);
const canImportBrowserCache = computed(() => Boolean(chatStore.sessionId && !isLoading.value && cachedMessageCount.value));
const lastUserMessage = computed(() => {
  for (let index = messages.value.length - 1; index >= 0; index -= 1) {
    if (messages.value[index]?.role === 'user') {
      return messages.value[index];
    }
  }
  return null;
});
const canRegenerateLast = computed(() => Boolean(canWriteConversation.value && lastUserMessage.value));
const messageParts = computed(() => {
  const map = {};
  messages.value.forEach((message) => {
    if (message.role === 'assistant' && message.renderMode === 'raw') {
      map[message.id] = { action: '', dialogue: '' };
      return;
    }
    if (message.role === 'assistant' && (message.action || message.dialogue)) {
      map[message.id] = {
        action: message.action && message.action !== '无' ? message.action : '',
        dialogue: message.dialogue || message.content || '',
      };
      return;
    }
    map[message.id] = formatMessage(message.content);
  });
  return map;
});

const filteredCharacters = computed(() => {
  const keyword = characterFilter.value.trim().toLowerCase();
  if (!keyword) {
    return characters.value;
  }
  return characters.value.filter((name) => name.toLowerCase().includes(keyword));
});

const handleSelectCharacter = async (name) => {
  if (!name || (name === selectedCharacter.value && chatStore.sessionId)) {
    return;
  }
  isEditingLastUser.value = false;
  await chatStore.selectCharacter(name);
};

const restoreFailedDraft = () => {
  if (chatStore.failedDraft && !messageInput.value) {
    messageInput.value = chatStore.failedDraft;
    chatStore.failedDraft = '';
  }
};

const handleSend = async () => {
  if (isLoading.value) return;
  if (inputSizeError.value) { chatStore.error = inputSizeError.value; return; }
  if (!messageInput.value.trim() && !queuedEvents.value.length) {
    return;
  }
  const text = messageInput.value;
  messageInput.value = '';
  if (isEditingLastUser.value) {
    if (!text.trim()) {
      return;
    }
    isEditingLastUser.value = false;
    await chatStore.regenerateFromLastUser(text, inputMode.value);
    restoreFailedDraft();
    await refreshLlmUsage();
    return;
  }
  await chatStore.sendMessage(text, inputMode.value);
  restoreFailedDraft();
  await refreshLlmUsage();
};

const handleQueueMessage = async () => {
  if (isEditingLastUser.value) {
    return;
  }
  const queued = chatStore.queueMessage(messageInput.value, inputMode.value);
  if (!queued) {
    return;
  }
  messageInput.value = '';
  await nextTick();
  messageInputRef.value?.focus();
};

const handleRemoveQueuedEvent = (eventId) => {
  chatStore.removeQueuedEvent(eventId);
};

const handleClearQueuedEvents = () => {
  chatStore.clearQueuedEvents();
};

const handleInputMode = (value) => {
  chatStore.setInputMode(value);
  nextTick(() => messageInputRef.value?.focus());
};

const handleKeydown = async (event) => {
  if (event.isComposing || isComposingMessage.value || event.keyCode === 229) {
    return;
  }
  if (event.key === 'Enter' && !event.shiftKey) {
    event.preventDefault();
    await handleSend();
  }
};

const handleCompositionStart = () => {
  isComposingMessage.value = true;
};

const handleCompositionEnd = () => {
  isComposingMessage.value = false;
};

const toggleStreamMode = () => {
  chatStore.setStreamMode(!streamMode.value);
};

const toggleVoice = () => {
  chatStore.setVoiceEnabled(!voiceEnabled.value);
};

const handleRefreshHistory = async () => {
  await chatStore.selectCharacter(selectedCharacter.value);
};

const handleClearHistory = async () => {
  if (!selectedCharacter.value) {
    return;
  }
  const confirmed = window.confirm(`确认清空你与「${selectedCharacter.value}」的历史对话吗？`);
  if (!confirmed) {
    return;
  }
  isEditingLastUser.value = false;
  await chatStore.clearCurrentCharacterHistory();
};

const handleRegenerateLast = async () => {
  if (!canRegenerateLast.value) {
    return;
  }
  isEditingLastUser.value = false;
  messageInput.value = '';
  await chatStore.regenerateFromLastUser(lastUserMessage.value.content);
  restoreFailedDraft();
  await refreshLlmUsage();
};

const handleEditLastUser = async () => {
  if (!canRegenerateLast.value) {
    return;
  }
  chatStore.clearQueuedEvents();
  messageInput.value = lastUserMessage.value.content || '';
  chatStore.setInputMode(lastUserMessage.value.inputMode || 'dialogue');
  isEditingLastUser.value = true;
  await nextTick();
  messageInputRef.value?.focus();
};

const handleCancelEditLastUser = () => {
  isEditingLastUser.value = false;
};

const handleCopyMarkdown = async () => {
  if (!canExportConversation.value) {
    return;
  }
  await chatStore.copyConversationMarkdown();
};

const handleCopyJson = async () => {
  if (!canExportConversation.value) {
    return;
  }
  await chatStore.copyConversationJson();
};

const handleDownloadMarkdown = () => {
  if (!canExportConversation.value) {
    return;
  }
  chatStore.downloadConversationMarkdown();
};

const handleDownloadJson = () => {
  if (!canExportConversation.value) {
    return;
  }
  chatStore.downloadConversationJson();
};

const confirmHistoryImport = (sourceLabel) => (
  window.confirm(`${sourceLabel}会替换当前会话上下文，并同步到后端用于后续对话。确认继续吗？`)
);

const handleImportBrowserCache = async () => {
  if (!canImportBrowserCache.value) {
    return;
  }
  if (!confirmHistoryImport('导入浏览器缓存')) {
    return;
  }
  isEditingLastUser.value = false;
  await chatStore.importFromBrowserCache();
};

const handleImportFileClick = () => {
  if (!canWriteConversation.value) {
    return;
  }
  historyFileInput.value?.click();
};

const handleImportFileChange = async (event) => {
  const file = event.target.files?.[0];
  event.target.value = '';
  if (!file) {
    return;
  }
  if (!confirmHistoryImport(`导入「${file.name}」`)) {
    return;
  }
  isEditingLastUser.value = false;
  await chatStore.importConversationFile(file);
};

const voiceStatusText = (message) => {
  const labels = {
    queued: '等待配音',
    translating: '正在转换日语对白',
    validating: '正在校验日语对白',
    synthesizing: '正在生成日语配音',
    downloading: '正在接收音频',
    failed: '配音生成失败',
    cancelled: '配音已取消',
    expired: '配音已过期',
  };
  return labels[message.voice?.status] || '';
};

const messageActorName = (message) => (
  message.actor?.display_name
  || (message.role === 'user' ? '训练员' : selectedCharacter.value || '角色')
);

const messageEventLabel = (message) => {
  if (!message.eventType) {
    return '';
  }
  if (message.eventType === 'narration') {
    return '旁白';
  }
  return DIALOGUE_INPUT_MODES[message.inputMode]?.shortLabel || message.eventType;
};

const formatMessage = (text) => {
  if (!text) {
    return { action: '', dialogue: '' };
  }
  const actionLines = [];
  const dialogueLines = [];
  let capturingDialogue = false;
  const actionLabels = new Set(['动作', '神态', '场景', '神情', '表情']);
  const dialogueLabels = new Set(['对白', '台词', '对话', 'tts', 'dialogue', 'speech']);
  const dialogueMarkers = ['对白：', '对白:', '台词：', '台词:', '对话：', '对话:', 'TTS：', 'TTS:'];

  const parseLabelledLine = (line) => {
    for (const marker of ['动作：', '动作:', '神态：', '神态:', '场景：', '场景:']) {
      if (line.startsWith(marker)) {
        return { kind: 'action', content: line.slice(marker.length).trim() };
      }
    }
    for (const marker of dialogueMarkers) {
      if (line.startsWith(marker)) {
        return { kind: 'dialogue', content: line.slice(marker.length).trim() };
      }
    }
    const match = line.match(/^([\u4e00-\u9fffA-Za-z]{1,8})[:：]\s*(.*)$/);
    if (!match) {
      return null;
    }
    const label = (match[1] || '').trim().toLowerCase();
    const content = (match[2] || '').trim();
    if (actionLabels.has(label)) {
      return { kind: 'action', content };
    }
    if (dialogueLabels.has(label)) {
      return { kind: 'dialogue', content };
    }
    return { kind: 'unknown', content };
  };

  const splitInlineDialogue = (content) => {
    let match = null;
    dialogueMarkers.forEach((marker) => {
      const index = content.indexOf(marker);
      if (index > 0 && (!match || index < match.index)) {
        match = { index, marker };
      }
    });
    if (!match) {
      return null;
    }
    const action = content.slice(0, match.index).trim();
    const dialogue = content.slice(match.index + match.marker.length).trim();
    if (!action || !dialogue) {
      return null;
    }
    return { action, dialogue };
  };

  text.split(/\n/).forEach((raw) => {
    const line = raw.trim();
    if (!line) {
      return;
    }

    const labelled = parseLabelledLine(line);
    if (labelled) {
      if (labelled.kind === 'action') {
        const inlineSplit = splitInlineDialogue(labelled.content);
        if (inlineSplit) {
          actionLines.push(inlineSplit.action);
          dialogueLines.push(inlineSplit.dialogue);
          capturingDialogue = true;
          return;
        }
        const inlineMatch = labelled.content.match(/^(.*?[。！？；;…])\s*([\u4e00-\u9fffA-Za-z]{1,8})[:：]\s*(.+)$/);
        if (inlineMatch) {
          const inlineAction = (inlineMatch[1] || '').trim();
          const inlineLabel = (inlineMatch[2] || '').trim().toLowerCase();
          const inlineDialogue = (inlineMatch[3] || '').trim();
          if (inlineAction && inlineDialogue && dialogueLabels.has(inlineLabel)) {
            actionLines.push(inlineAction);
            dialogueLines.push(inlineDialogue);
            capturingDialogue = true;
            return;
          }
        }
        capturingDialogue = false;
        if (labelled.content) {
          actionLines.push(labelled.content);
        }
        return;
      }

      if (labelled.kind === 'dialogue') {
        capturingDialogue = true;
        if (labelled.content) {
          dialogueLines.push(labelled.content);
        }
        return;
      }

      if (labelled.kind === 'unknown' && (capturingDialogue || actionLines.length)) {
        capturingDialogue = true;
        if (labelled.content) {
          dialogueLines.push(labelled.content);
        }
        return;
      }
    }

    if (capturingDialogue) {
      dialogueLines.push(line);
      return;
    }
    actionLines.push(line);
  });

  if (dialogueLines.length) {
    return {
      action: actionLines.join(' '),
      dialogue: dialogueLines.join(' '),
    };
  }

  const fallback = actionLines.join(' ') || text.trim();
  const splitMatch = fallback.match(/([。！？；;])(.+)/);
  if (splitMatch) {
    const index = splitMatch.index ?? -1;
    if (index >= 0) {
      const actionPart = fallback.slice(0, index + 1).trim();
      const dialoguePart = fallback.slice(index + 1).trim();
      if (dialoguePart) {
        return {
          action: actionPart,
          dialogue: dialoguePart,
        };
      }
    }
  }

  return {
    action: '',
    dialogue: fallback,
  };
};

const formatTokenCount = (value) => new Intl.NumberFormat('zh-CN').format(
  Number(value || 0),
);

const formatCacheRate = (value) => `${Math.round(Number(value || 0) * 100)}%`;

const formatUsageDuration = (value) => {
  const milliseconds = Number(value || 0);
  if (milliseconds < 1000) {
    return `${milliseconds}ms`;
  }
  return `${(milliseconds / 1000).toFixed(1)}s`;
};

const usageFeatureLabel = (feature) => ({
  dialogue_turn: '单角色对话',
  director_turn: '导演回合',
  director_regenerate: '重新生成',
  stage_turn: '舞台回合',
}[feature] || '模型调用');

const refreshLlmUsage = async () => {
  if (
    !llmUsageEnabled.value
    || !userUuid.value
    || llmUsageLoading.value
  ) {
    return;
  }
  llmUsageLoading.value = true;
  try {
    llmUsage.value = await fetchRecentLlmUsage(userUuid.value);
  } catch (_err) {
    // Usage is optional observability. A stale card must not block dialogue.
  } finally {
    llmUsageLoading.value = false;
  }
};

onMounted(async () => {
  await chatStore.initCharacters();
  await refreshLlmUsage();
});
</script>

<template>
  <div class="app-shell">
    <div class="app-glow"></div>
    <header class="topbar">
      <div>
        <p class="eyebrow">Umamusume Voice Agent</p>
        <h1>{{ appMode === 'director' ? '赛马娘导演模式' : '赛马娘对话控制台' }}</h1>
        <p class="subtitle">
          {{ appMode === 'director'
            ? '选择场景和参加角色，让导演安排环境变化与依次回应。'
            : '选择角色、查看人格提示词，开启多轮文本对话。' }}
        </p>
      </div>
      <div class="status-panel">
        <div v-if="directorEnabled" class="app-mode-switch">
          <button
            type="button"
            :class="{ active: appMode === 'dialogue' }"
            @click="appMode = 'dialogue'"
          >
            单角色
          </button>
          <button
            type="button"
            :class="{ active: appMode === 'director' }"
            @click="appMode = 'director'"
          >
            导演模式
          </button>
        </div>
        <div class="status-pill">{{ streamMode ? '流式' : '非流式' }}</div>
        <details v-if="llmUsageEnabled" class="usage-details">
          <summary class="status-pill usage-summary">
            DeepSeek
            <template v-if="llmUsage?.today">
              · 命中 {{ formatCacheRate(llmUsage.today.cache_hit_rate) }}
            </template>
          </summary>
          <div class="usage-popover">
            <div class="usage-popover-heading">
              <div>
                <strong>最近用量</strong>
                <span>仅当前浏览器</span>
              </div>
              <span v-if="llmUsageLoading">更新中…</span>
            </div>
            <div class="usage-section">
              <div class="usage-section-title">
                <span>今日（本实例）</span>
                <span>{{ formatTokenCount(llmUsage?.today?.request_count) }} 次请求</span>
              </div>
              <div class="usage-grid">
                <span>缓存输入<strong>{{ formatTokenCount(llmUsage?.today?.cached_input_tokens) }}</strong></span>
                <span>未缓存输入<strong>{{ formatTokenCount(llmUsage?.today?.uncached_input_tokens) }}</strong></span>
                <span>输出<strong>{{ formatTokenCount(llmUsage?.today?.completion_tokens) }}</strong></span>
                <span>其中推理<strong>{{ formatTokenCount(llmUsage?.today?.reasoning_tokens) }}</strong></span>
              </div>
            </div>
            <div v-if="latestLlmOperation" class="usage-section latest">
              <div class="usage-section-title">
                <span>最近一轮 · {{ usageFeatureLabel(latestLlmOperation.feature) }}</span>
                <span>{{ formatUsageDuration(latestLlmOperation.latency_ms) }}</span>
              </div>
              <div class="usage-grid">
                <span>请求<strong>{{ formatTokenCount(latestLlmOperation.request_count) }}</strong></span>
                <span>缓存命中<strong>{{ formatCacheRate(latestLlmOperation.cache_hit_rate) }}</strong></span>
                <span>未缓存输入<strong>{{ formatTokenCount(latestLlmOperation.uncached_input_tokens) }}</strong></span>
                <span>输出<strong>{{ formatTokenCount(latestLlmOperation.completion_tokens) }}</strong></span>
              </div>
            </div>
            <p class="usage-note">
              HF Space 休眠、重启或换实例后会重新累计。
            </p>
          </div>
        </details>
        <button
          v-if="ttsEnabled"
          type="button"
          :class="['status-pill', 'status-button', { active: voiceEnabled }]"
          :aria-pressed="voiceEnabled"
          :title="voiceEnabled ? '点击关闭后续对白的语音合成' : '点击开启后续对白的语音合成'"
          @click="toggleVoice"
        >
          TTS {{ voiceEnabled ? '开启' : '关闭' }}
        </button>
        <div v-else class="status-pill">文本模式</div>
      </div>
    </header>

    <RateLimitNotice />
    <div v-if="appMode === 'dialogue'" class="layout">
      <aside class="sidebar">
        <section class="card">
          <div class="card-header">
            <h2>角色选择</h2>
            <span class="meta">{{ characters.length }} 人</span>
          </div>
          <input
            v-model="characterFilter"
            class="search-input"
            type="text"
            placeholder="搜索角色"
          />
          <div class="character-list">
            <button
              v-for="name in filteredCharacters"
              :key="name"
              :class="['character-item', { active: name === selectedCharacter }]"
              :disabled="isLoading && !chatStore.isSelecting"
              @click="handleSelectCharacter(name)"
            >
              <span class="character-name">{{ name }}</span>
              <span class="character-tag" v-if="name === selectedCharacter">已加载</span>
            </button>
          </div>
        </section>

        <section v-if="ttsEnabled" class="card">
          <div class="card-header">
            <h2>角色声音</h2>
            <span class="meta">参考音色</span>
          </div>
          <div v-if="voicePreviewUrl" class="audio-preview">
            <audio :src="voicePreviewUrl" controls preload="none"></audio>
            <p class="hint">点击试听，感受角色音色。</p>
          </div>
          <p v-else class="hint muted">加载角色后即可试听声音。</p>
        </section>

        <section class="card">
          <div class="card-header" @click="promptOpen = !promptOpen">
            <h2>人格提示词</h2>
            <button class="link-button">{{ promptOpen ? '收起' : '展开' }}</button>
          </div>
          <div v-if="promptOpen" class="prompt-preview">
            <pre>{{ systemPrompt || '尚未加载角色提示词。' }}</pre>
          </div>
          <p v-else class="hint">点击展开查看完整提示词。</p>
        </section>
      </aside>

      <main class="chat-panel">
        <section class="chat-header">
          <div>
            <h2>{{ selectedCharacter || '未选择角色' }}</h2>
            <p class="meta">对话保存在当前浏览器。清除站点数据或更换设备前，可以导出备份。</p>
            <details v-if="userUuid" class="meta">
              <summary>存档身份与旧记录</summary>
              <p>当前公开 UUID <code>{{ userUuid }}</code></p>
              <p v-if="chatStore.legacyBrowserUuid">旧版 UUID <code>{{ chatStore.legacyBrowserUuid }}</code></p>
              <button v-if="selectedCharacter && chatStore.legacyBrowserUuid" class="tool-button"
                @click="chatStore.downloadLegacyConversation('browser')">下载本机旧对话</button>
              <button v-if="selectedCharacter && chatStore.hasRestoredArchive" class="tool-button"
                @click="chatStore.downloadLegacyConversation('server')">下载后台恢复的旧对话</button>
            </details>
            <p v-if="selectedCharacter" class="meta">已恢复历史 {{ restoredHistoryMessages }} 条，当前显示 {{ messages.length }} 条。</p>
          </div>
          <div class="toggle-group">
            <label class="toggle">
              <input type="checkbox" :checked="streamMode" @change="toggleStreamMode" />
              <span>流式输出</span>
            </label>
            <label v-if="ttsEnabled" class="toggle">
              <input type="checkbox" :checked="voiceEnabled" @change="toggleVoice" />
              <span>语音合成</span>
            </label>
            <button class="tool-button" :disabled="!canExportConversation" @click="handleCopyMarkdown">复制 Markdown</button>
            <button class="tool-button" :disabled="!canExportConversation" @click="handleDownloadMarkdown">下载 Markdown</button>
            <button class="tool-button" :disabled="!canExportConversation" @click="handleCopyJson">复制 JSON</button>
            <button class="tool-button" :disabled="!canExportConversation" @click="handleDownloadJson">下载 JSON</button>
            <button class="tool-button" :disabled="!canImportBrowserCache" @click="handleImportBrowserCache">
              导入缓存<span v-if="cachedMessageCount"> {{ cachedMessageCount }}</span>
            </button>
            <button class="tool-button" :disabled="!canWriteConversation" @click="handleImportFileClick">导入文件</button>
            <input
              ref="historyFileInput"
              class="file-input"
              type="file"
              accept=".md,.markdown,.json,text/markdown,application/json"
              @change="handleImportFileChange"
            />
            <button class="tool-button" :disabled="!canRegenerateLast" @click="handleRegenerateLast">重生成上一轮</button>
            <button class="tool-button" :disabled="!canRegenerateLast" @click="handleEditLastUser">编辑上一句</button>
            <button class="tool-button" :disabled="!selectedCharacter || isLoading" @click="handleRefreshHistory">查看历史</button>
            <button class="tool-button danger" :disabled="!canWriteConversation" @click="handleClearHistory">清空本角色历史</button>
          </div>
        </section>

        <section class="chat-window">
          <div v-if="!messages.length" class="empty-state">
            <h3>开始对话吧</h3>
            <p>输入一句话，角色会用指定人格与你对话。</p>
          </div>

          <template v-for="message in conversationRows" :key="message.key">
            <MemoryCheckpoint
              v-if="message.kind === 'memory'"
              :checkpoint="message.checkpoint"
              :location-known="message.locationKnown"
              :active="Boolean(chatStore.contextCheckpoint && message.checkpoint.checkpoint_id === chatStore.contextCheckpoint.checkpoint_id)"
            />
            <div
              v-else
              :class="['message', message.role, message.inputMode]"
            >
              <div class="message-meta">
                <span>
                  {{ messageActorName(message) }}
                  <span v-if="messageEventLabel(message)" class="event-label">
                    · {{ messageEventLabel(message) }}
                  </span>
                </span>
                <span class="status" v-if="message.status === 'streaming'">{{ chatStore.compactionStatus || '生成中…' }}</span>
              </div>
              <div class="message-body">
                <template v-if="message.role === 'assistant'">
                  <template v-if="message.renderMode === 'raw'">
                    <pre class="stream-raw">{{ message.content }}</pre>
                  </template>
                  <template v-else>
                    <div v-if="messageParts[message.id]?.action" class="line action-line">
                      <span class="line-tag action-tag">动作</span>
                      <span class="line-text">{{ messageParts[message.id].action }}</span>
                    </div>
                    <div v-if="messageParts[message.id]?.dialogue" class="line dialogue-line">
                      <span class="line-tag dialogue-tag">对白</span>
                      <p class="line-text">{{ messageParts[message.id].dialogue }}</p>
                    </div>
                  </template>
                </template>
                <template v-else>
                  <p>{{ message.content }}</p>
                </template>
              </div>

              <div
                v-if="ttsEnabled && message.role === 'assistant' && message.voice?.job_id"
                class="message-audio"
              >
                <JobAudioButton
                  v-if="message.voice.status === 'ready'"
                  :key="message.voice.job_id"
                  :job-id="message.voice.job_id"
                  class="audio-button"
                  @error="chatStore.error = $event"
                />
                <span
                  class="audio-status"
                  v-if="message.voice.status !== 'ready'"
                >
                  {{ voiceStatusText(message) }}
                </span>
              </div>
            </div>
          </template>
        </section>

        <section class="chat-input">
          <div v-if="dialogueEventsEnabled" class="input-mode-selector" aria-label="消息类型">
            <button
              v-for="option in inputModeOptions"
              :key="option.value"
              type="button"
              :class="['input-mode-button', { active: inputMode === option.value }]"
              :disabled="!canWriteConversation"
              @click="handleInputMode(option.value)"
            >
              {{ option.label }}
            </button>
          </div>
          <div v-if="queuedEvents.length" class="queued-events">
            <div class="queued-events-header">
              <span>待发送事件 {{ queuedEvents.length }} 条</span>
              <button type="button" class="inline-link" @click="handleClearQueuedEvents">全部清除</button>
            </div>
            <div class="queued-event-list">
              <div v-for="event in queuedEvents" :key="event.id" class="queued-event">
                <span class="queued-event-type">
                  {{ DIALOGUE_INPUT_MODES[event.inputMode]?.shortLabel || event.event_type }}
                </span>
                <span class="queued-event-content">{{ event.content }}</span>
                <button
                  type="button"
                  class="queued-event-remove"
                  :aria-label="`删除${event.content}`"
                  @click="handleRemoveQueuedEvent(event.id)"
                >
                  ×
                </button>
              </div>
            </div>
          </div>
          <div class="input-box">
            <textarea
              ref="messageInputRef"
              v-model="messageInput"
              :aria-invalid="Boolean(inputSizeError)"
              rows="3"
              :placeholder="dialogueEventsEnabled ? activeInputPreset.placeholder : '输入对话内容，Enter 发送，Shift+Enter 换行'"
              @keydown="handleKeydown"
              @compositionstart="handleCompositionStart"
              @compositionend="handleCompositionEnd"
              :disabled="!canWriteConversation"
            ></textarea>
            <div class="input-actions">
              <button
                v-if="contextEventBatchEnabled"
                class="queue-button"
                :disabled="!canWriteConversation || isEditingLastUser || !messageInput.trim() || Boolean(inputSizeError)"
                @click="handleQueueMessage"
              >
                加入
              </button>
              <button
                class="send-button"
                :disabled="!canWriteConversation || (!messageInput.trim() && !queuedEvents.length) || Boolean(inputSizeError)"
                @click="handleSend"
              >
                发送
              </button>
            </div>
          </div>
          <div class="meta-row">
            <span :class="inputSizeError ? 'error' : 'hint'">{{ inputChars.toLocaleString() }} / {{ MAX_INPUT_CHARS.toLocaleString() }} 字符（含待发送事件）</span>
            <span v-if="inputSizeError" class="error" role="alert">{{ inputSizeError }}</span>
            <span v-if="chatStore.cacheWarning" class="error">{{ chatStore.cacheWarning }}</span>
            <span v-if="chatStore.compactionStatus" class="hint" role="status">{{ chatStore.compactionStatus }}</span>
            <span v-else-if="chatStore.contextCheckpoint" class="hint">
              历史记忆第 {{ chatStore.contextCheckpoint.revision }} 版 · 已整理 {{ chatStore.contextCheckpoint.covered_messages }} 条较早消息（原文仍保留）
            </span>
            <span v-if="error" class="error">{{ error }}</span>
            <span v-else-if="exportNotice" class="success">{{ exportNotice }}</span>
            <span v-else-if="isEditingLastUser" class="hint">
              正在编辑上一句，发送后会从该轮重新生成。
              <button class="inline-link" type="button" @click="handleCancelEditLastUser">取消</button>
            </span>
            <span v-else-if="queuedEvents.length" class="hint">
              “加入”不会调用模型；点击“发送”后会把这些事件按顺序加入上下文，并只生成一次回复。
            </span>
            <span v-else-if="dialogueEventsEnabled" class="hint">
              {{ inputMode === 'scene_event'
                ? '环境变化会作为共享剧情信息发送，当前角色会观察并主动回应。'
                : inputMode === 'action'
                  ? '动作会明确标记为训练员行为，避免被误认为对白。'
                  : '对白会明确标记为训练员发言。' }}
            </span>
            <span v-else class="hint">支持多轮文本对话；当前后端使用兼容对话协议。</span>
          </div>
        </section>
      </main>
    </div>
    <DirectorMode
      v-else
      :characters="characters"
      :user-uuid="userUuid"
      :max-participants="directorMaxParticipants"
      :max-speakers="directorMaxSpeakers"
      :tts-enabled="ttsEnabled"
      :voice-enabled="voiceEnabled"
      @usage-changed="refreshLlmUsage"
    />
  </div>
</template>

<style scoped>
@import url('https://fonts.googleapis.com/css2?family=Sora:wght@300;400;500;600;700&family=ZCOOL+KuaiLe&display=swap');

:global(:root) {
  --bg: #f3ece2;
  --bg-strong: #e8d8c7;
  --panel: #fffaf2;
  --panel-strong: #f7efe4;
  --accent: #1a6f6b;
  --accent-strong: #165e5a;
  --accent-warm: #d1783b;
  --text: #182526;
  --muted: #6a6f6a;
  --border: #e2d2c2;
  --shadow: 0 18px 50px rgba(33, 41, 38, 0.12);
}

.app-shell {
  min-height: 100vh;
  padding: 32px clamp(16px, 4vw, 48px) 48px;
  font-family: 'Sora', 'Noto Sans SC', sans-serif;
  color: var(--text);
  background:
    radial-gradient(circle at top right, rgba(209, 120, 59, 0.18), transparent 40%),
    radial-gradient(circle at 10% 20%, rgba(26, 111, 107, 0.18), transparent 45%),
    linear-gradient(135deg, var(--bg), var(--bg-strong));
  position: relative;
}

.app-glow {
  position: fixed;
  inset: 0;
  background-image: radial-gradient(rgba(255, 255, 255, 0.8) 1px, transparent 1px);
  background-size: 28px 28px;
  opacity: 0.35;
  pointer-events: none;
}

.topbar {
  position: relative;
  /* Keep header popovers above the dialogue/director cards that follow it. */
  z-index: 30;
  display: flex;
  justify-content: space-between;
  align-items: flex-start;
  gap: 24px;
  padding: 24px 32px;
  border-radius: 24px;
  background: var(--panel);
  box-shadow: var(--shadow);
  margin-bottom: 28px;
}

.eyebrow {
  text-transform: uppercase;
  letter-spacing: 0.22em;
  font-size: 12px;
  color: var(--accent);
  margin-bottom: 8px;
}

h1 {
  font-family: 'ZCOOL KuaiLe', sans-serif;
  font-size: clamp(32px, 3.6vw, 46px);
  margin: 0 0 6px;
  letter-spacing: 0.02em;
}

.subtitle {
  margin: 0;
  color: var(--muted);
  font-size: 14px;
}

.status-panel {
  position: relative;
  display: flex;
  flex-wrap: wrap;
  justify-content: flex-end;
  gap: 10px;
}

.usage-details {
  position: relative;
}

.usage-summary {
  cursor: pointer;
  list-style: none;
  white-space: nowrap;
}

.usage-summary::-webkit-details-marker {
  display: none;
}

.usage-details[open] .usage-summary {
  border-color: var(--accent);
  background: rgba(26, 111, 107, 0.1);
}

.usage-popover {
  position: absolute;
  top: calc(100% + 10px);
  right: 0;
  z-index: 40;
  box-sizing: border-box;
  width: min(390px, calc(100vw - 40px));
  padding: 16px;
  border: 1px solid var(--border);
  border-radius: 18px;
  background: #fffdf8;
  box-shadow: 0 16px 40px rgba(33, 41, 38, 0.18);
}

.usage-popover-heading,
.usage-popover-heading > div,
.usage-section-title {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}

.usage-popover-heading > div {
  justify-content: flex-start;
}

.usage-popover-heading span,
.usage-section-title,
.usage-note {
  color: var(--muted);
  font-size: 11px;
}

.usage-section {
  margin-top: 13px;
  padding-top: 12px;
  border-top: 1px solid var(--border);
}

.usage-section.latest {
  border-top-style: dashed;
}

.usage-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 8px;
  margin-top: 9px;
}

.usage-grid span {
  display: flex;
  flex-direction: column;
  gap: 3px;
  padding: 8px 10px;
  border-radius: 10px;
  background: var(--panel-strong);
  color: var(--muted);
  font-size: 10px;
}

.usage-grid strong {
  color: var(--text);
  font-size: 13px;
}

.usage-note {
  margin: 12px 0 0;
  line-height: 1.55;
}

.app-mode-switch {
  display: flex;
  padding: 3px;
  border: 1px solid var(--border);
  border-radius: 999px;
  background: var(--panel-strong);
}

.app-mode-switch button {
  border: 0;
  border-radius: 999px;
  background: transparent;
  color: var(--muted);
  cursor: pointer;
  padding: 5px 10px;
  font: inherit;
  font-size: 11px;
}

.app-mode-switch button.active {
  background: #fff;
  color: var(--accent-strong);
  box-shadow: 0 2px 8px rgba(33, 41, 38, 0.08);
}

.status-pill {
  padding: 8px 14px;
  border-radius: 999px;
  background: var(--panel-strong);
  border: 1px solid var(--border);
  font-size: 12px;
  color: var(--accent-strong);
}

.status-button {
  appearance: none;
  font: inherit;
  font-size: 12px;
  cursor: pointer;
  transition:
    background 0.18s ease,
    border-color 0.18s ease,
    box-shadow 0.18s ease,
    transform 0.18s ease;
}

.status-button:hover {
  border-color: var(--accent);
  transform: translateY(-1px);
}

.status-button:focus-visible {
  outline: 2px solid var(--accent);
  outline-offset: 2px;
}

.status-button.active {
  background: rgba(37, 119, 113, 0.12);
  border-color: var(--accent);
  box-shadow: 0 2px 8px rgba(37, 119, 113, 0.12);
}

.layout {
  position: relative;
  z-index: 1;
  display: grid;
  grid-template-columns: minmax(260px, 320px) 1fr;
  gap: 24px;
}

.sidebar {
  display: flex;
  flex-direction: column;
  gap: 20px;
}

.card {
  background: var(--panel);
  border-radius: 20px;
  padding: 18px;
  border: 1px solid var(--border);
  box-shadow: var(--shadow);
}

.card-header {
  display: flex;
  justify-content: space-between;
  align-items: center;
  margin-bottom: 12px;
}

.card-header h2 {
  font-size: 18px;
  margin: 0;
}

.meta {
  font-size: 12px;
  color: var(--muted);
}

.search-input {
  width: 100%;
  padding: 10px 12px;
  border-radius: 12px;
  border: 1px solid var(--border);
  background: #fff;
  margin-bottom: 12px;
}

.character-list {
  display: flex;
  flex-direction: column;
  gap: 8px;
  max-height: 320px;
  overflow: auto;
}

.character-item {
  display: flex;
  justify-content: space-between;
  align-items: center;
  padding: 10px 12px;
  border-radius: 12px;
  border: 1px solid transparent;
  background: #fff;
  cursor: pointer;
  transition: all 0.2s ease;
}

.character-item:hover {
  border-color: var(--accent-warm);
  transform: translateX(2px);
}

.character-item.active {
  background: rgba(26, 111, 107, 0.12);
  border-color: var(--accent);
}

.character-tag {
  font-size: 11px;
  color: var(--accent-strong);
  background: rgba(26, 111, 107, 0.12);
  padding: 2px 8px;
  border-radius: 999px;
}

.audio-preview audio {
  width: 100%;
  margin-top: 6px;
}

.hint {
  font-size: 13px;
  color: var(--muted);
  margin: 6px 0 0;
}

.hint.muted {
  color: #9aa09c;
}

.link-button {
  border: none;
  background: none;
  color: var(--accent);
  cursor: pointer;
  font-size: 12px;
}

.inline-link {
  border: none;
  background: transparent;
  color: var(--accent-strong);
  cursor: pointer;
  font-size: 12px;
  font-weight: 600;
  padding: 0 0 0 6px;
}

.prompt-preview {
  max-height: 240px;
  overflow: auto;
  background: #fff;
  border-radius: 12px;
  padding: 12px;
  border: 1px solid var(--border);
}

.prompt-preview pre {
  margin: 0;
  font-size: 12px;
  white-space: pre-wrap;
  line-height: 1.5;
}

.chat-panel {
  display: grid;
  grid-template-rows: auto 1fr auto;
  gap: 16px;
}

.chat-header {
  display: flex;
  justify-content: space-between;
  align-items: center;
  padding: 18px 22px;
  background: var(--panel);
  border-radius: 20px;
  border: 1px solid var(--border);
  box-shadow: var(--shadow);
}

.chat-header h2 {
  margin: 0 0 4px;
}

.toggle-group {
  display: flex;
  flex-wrap: wrap;
  justify-content: flex-end;
  gap: 12px;
}

.toggle {
  display: flex;
  align-items: center;
  gap: 6px;
  font-size: 12px;
  color: var(--muted);
}

.tool-button {
  border: 1px solid var(--border);
  background: #fff;
  color: var(--text);
  border-radius: 999px;
  padding: 6px 12px;
  font-size: 12px;
  cursor: pointer;
}

.tool-button:hover {
  border-color: var(--accent);
  color: var(--accent-strong);
}

.tool-button.danger {
  border-color: rgba(192, 72, 61, 0.35);
  color: #b1443b;
}

.tool-button:disabled {
  cursor: not-allowed;
  opacity: 0.6;
}

.file-input {
  display: none;
}

.chat-window {
  background: rgba(255, 255, 255, 0.7);
  border-radius: 22px;
  padding: 24px;
  border: 1px solid var(--border);
  box-shadow: var(--shadow);
  min-height: 420px;
  overflow-y: auto;
}

.empty-state {
  text-align: center;
  color: var(--muted);
  margin-top: 120px;
}

.message {
  padding: 14px 16px;
  border-radius: 16px;
  margin-bottom: 16px;
  border: 1px solid transparent;
}

.message.user {
  background: #fff;
  border-color: var(--border);
}

.message.user.action {
  border-left: 4px solid var(--accent-warm);
}

.message.user.scene_event {
  background: rgba(64, 91, 127, 0.08);
  border-color: rgba(64, 91, 127, 0.24);
  border-left: 4px solid #546d8c;
}

.message.assistant {
  background: rgba(26, 111, 107, 0.08);
  border-color: rgba(26, 111, 107, 0.2);
}

.message-meta {
  display: flex;
  justify-content: space-between;
  font-size: 12px;
  color: var(--muted);
  margin-bottom: 6px;
}

.event-label {
  color: var(--accent-strong);
  font-weight: 600;
}

.message-body {
  font-size: 14px;
  line-height: 1.6;
}

.stream-raw {
  margin: 0;
  white-space: pre-wrap;
  word-break: break-word;
  font: inherit;
  line-height: 1.7;
}

.line {
  display: flex;
  align-items: flex-start;
  gap: 10px;
  margin-bottom: 8px;
}

.line:last-child {
  margin-bottom: 0;
}

.line-tag {
  display: inline-flex;
  align-items: center;
  padding: 2px 8px;
  border-radius: 999px;
  font-size: 11px;
  font-weight: 600;
  letter-spacing: 0.08em;
}

.action-tag {
  background: rgba(106, 111, 106, 0.15);
  color: var(--muted);
}

.dialogue-tag {
  background: rgba(26, 111, 107, 0.18);
  color: var(--accent-strong);
}

.line-text {
  margin: 0;
  line-height: 1.6;
  flex: 1;
}

.message-audio {
  display: flex;
  align-items: center;
  gap: 10px;
  margin-top: 10px;
}

.audio-button {
  background: var(--accent);
  color: #fff;
  border: none;
  padding: 6px 12px;
  border-radius: 999px;
  cursor: pointer;
  font-size: 12px;
}

.audio-button:disabled {
  background: #9bbab8;
  cursor: not-allowed;
}

.audio-status {
  font-size: 12px;
  color: var(--muted);
}

.chat-input {
  background: var(--panel);
  border-radius: 20px;
  padding: 18px;
  border: 1px solid var(--border);
  box-shadow: var(--shadow);
}

.input-mode-selector {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  margin-bottom: 12px;
}

.input-mode-button {
  border: 1px solid var(--border);
  border-radius: 999px;
  background: #fff;
  color: var(--muted);
  padding: 7px 13px;
  font: inherit;
  font-size: 12px;
  cursor: pointer;
  transition: 0.15s ease;
}

.input-mode-button:hover:not(:disabled) {
  border-color: var(--accent);
  color: var(--accent-strong);
}

.input-mode-button.active {
  border-color: var(--accent);
  background: rgba(26, 111, 107, 0.12);
  color: var(--accent-strong);
  font-weight: 600;
}

.input-mode-button:disabled {
  cursor: not-allowed;
  opacity: 0.55;
}

.queued-events {
  margin-bottom: 12px;
  padding: 12px;
  border: 1px dashed rgba(26, 111, 107, 0.38);
  border-radius: 14px;
  background: rgba(26, 111, 107, 0.05);
}

.queued-events-header {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 12px;
  margin-bottom: 8px;
  color: var(--accent-strong);
  font-size: 12px;
  font-weight: 600;
}

.queued-event-list {
  display: grid;
  gap: 7px;
}

.queued-event {
  display: grid;
  grid-template-columns: auto minmax(0, 1fr) auto;
  align-items: center;
  gap: 9px;
  padding: 8px 10px;
  border-radius: 10px;
  background: rgba(255, 255, 255, 0.78);
}

.queued-event-type {
  padding: 2px 7px;
  border-radius: 999px;
  background: rgba(26, 111, 107, 0.13);
  color: var(--accent-strong);
  font-size: 11px;
  font-weight: 600;
}

.queued-event-content {
  overflow: hidden;
  color: var(--text);
  font-size: 12px;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.queued-event-remove {
  border: 0;
  background: transparent;
  color: var(--muted);
  cursor: pointer;
  font-size: 18px;
  line-height: 1;
}

.input-box {
  display: flex;
  gap: 12px;
}

.input-actions {
  display: flex;
  flex-direction: column;
  gap: 8px;
}

textarea {
  flex: 1;
  border-radius: 14px;
  border: 1px solid var(--border);
  padding: 12px;
  font-family: inherit;
  resize: none;
}

.send-button {
  background: var(--accent-warm);
  border: none;
  color: #fff;
  padding: 0 18px;
  border-radius: 14px;
  cursor: pointer;
  font-weight: 600;
  flex: 1;
}

.send-button:disabled {
  background: #d6b59f;
  cursor: not-allowed;
}

.queue-button {
  flex: 1;
  min-width: 72px;
  border: 1px solid rgba(26, 111, 107, 0.38);
  border-radius: 14px;
  background: rgba(26, 111, 107, 0.08);
  color: var(--accent-strong);
  cursor: pointer;
  font-weight: 600;
}

.queue-button:disabled {
  cursor: not-allowed;
  opacity: 0.55;
}

.meta-row {
  margin-top: 8px;
  font-size: 12px;
}

.meta-row > span {
  display: block;
  margin-top: 4px;
}

.error {
  color: #c0483d;
}

.success {
  color: var(--accent-strong);
}

@media (max-width: 980px) {
  .layout {
    grid-template-columns: 1fr;
  }

  .topbar {
    flex-direction: column;
    align-items: flex-start;
  }

  .status-panel {
    width: 100%;
    justify-content: flex-start;
  }

  .usage-popover {
    right: auto;
    left: 0;
  }

  .toggle-group {
    flex-direction: column;
    align-items: flex-start;
  }

  .input-box {
    flex-direction: column;
  }

  .input-actions {
    flex-direction: row;
  }

  .send-button,
  .queue-button {
    height: 44px;
  }
}
</style>

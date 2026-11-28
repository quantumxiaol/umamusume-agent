<script setup>
import { computed, nextTick, onMounted, ref, watch } from 'vue';

import { DIALOGUE_INPUT_MODES } from '@/stores/chatStore';
import { useDirectorStore } from '@/stores/directorStore';
import MemoryCheckpoint from '@/components/MemoryCheckpoint.vue';
import JobAudioButton from '@/components/JobAudioButton.vue';
import { buildSceneMemoryTimeline } from '@/services/memoryTimeline';
import { MAX_INPUT_CHARS, characterCount, inputBatchError } from '@/services/inputLimits';
import { buildSceneMarkdown, downloadSceneMarkdown } from '@/services/sceneMarkdown';


const props = defineProps({
  characters: {
    type: Array,
    default: () => [],
  },
  userUuid: {
    type: String,
    default: '',
  },
  maxParticipants: {
    type: Number,
    default: 3,
  },
  maxSpeakers: {
    type: Number,
    default: 2,
  },
  ttsEnabled: {
    type: Boolean,
    default: false,
  },
  voiceEnabled: {
    type: Boolean,
    default: false,
  },
});
const emit = defineEmits(['usage-changed']);

const store = useDirectorStore();
const timelineRows = computed(() => buildSceneMemoryTimeline(store.events, store.contextCheckpoints));
const input = ref('');
const inputContents = computed(() => [...store.queuedEvents.map((event) => event.content), ...(input.value ? [input.value] : [])]);
const inputChars = computed(() => inputContents.value.reduce((sum, text) => sum + characterCount(text), 0));
const inputSizeError = computed(() => inputBatchError(inputContents.value));
const inputRef = ref(null);
const isComposing = ref(false);
const characterFilter = ref('');
const exportNotice = ref('');
watch(() => store.sessionId, () => { exportNotice.value = ''; });

const exportScene = async (copy = false) => {
  exportNotice.value = '';
  try {
    const snapshot = store._currentSnapshot();
    if (!snapshot) return;
    if (copy) {
      await navigator.clipboard.writeText(buildSceneMarkdown(snapshot));
    } else {
      downloadSceneMarkdown(snapshot);
    }
    exportNotice.value = copy ? '已复制剧情 Markdown。' : '已下载剧情纪念册（不用于恢复历史）。';
  } catch (_error) {
    exportNotice.value = copy ? '复制失败，请使用下载 Markdown。' : '导出失败，请重试。';
  }
};

const inputModes = Object.entries(DIALOGUE_INPUT_MODES).map(([value, item]) => ({
  value,
  ...item,
}));
const selectedTemplate = computed(() => store.templates.find(
  (item) => item.template_id === store.selectedTemplateId,
));
const canCreateScene = computed(() => {
  const sceneReady = store.sceneSource === 'custom'
    ? Boolean(store.customScene.location.trim())
    : Boolean(store.selectedTemplateId);
  return sceneReady
    && Boolean(store.selectedCharacterNames.length)
    && !store.isLoading;
});
const filteredCharacters = computed(() => {
  const keyword = characterFilter.value.trim().toLowerCase();
  return keyword
    ? props.characters.filter((name) => name.toLowerCase().includes(keyword))
    : props.characters;
});
const stateItems = computed(() => {
  const labels = {
    location: '地点',
    sub_location: '位置',
    time: '时间',
    weather: '天气',
    lighting: '光线',
    atmosphere: '氛围',
    ambient_sound: '环境声',
  };
  return Object.entries(labels)
    .map(([key, label]) => ({ label, value: store.sceneState?.[key] }))
    .filter((item) => item.value);
});
const latestCharacterReplyId = computed(() => {
  for (let index = store.events.length - 1; index >= 0; index -= 1) {
    if (store.events[index]?.event_type === 'character_reply') {
      return store.events[index].event_id;
    }
  }
  return '';
});

const eventActorName = (event) => event.actor?.display_name || '环境';
const eventKind = (event) => {
  const labels = {
    dialogue: '对白',
    action: '动作',
    scene_event: '环境事件',
    scene_change: '场景变化',
    narration: '旁白',
    character_reply: '角色回应',
  };
  return labels[event.event_type] || event.event_type;
};

const voiceStatusText = (event) => {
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
  return labels[event.voice?.status] || '';
};

const regenerateReply = async (event) => {
  await store.regenerateReply(
    event,
    props.ttsEnabled && props.voiceEnabled,
  );
  emit('usage-changed');
};

const toggleCharacter = (name) => {
  store.toggleCharacter(name, props.maxParticipants);
};

const createScene = async () => {
  await store.createScene(props.userUuid);
};

const resumeScene = async (sessionId) => {
  await store.resumeScene(sessionId, props.userUuid);
};

const deleteHistoryScene = async (scene) => {
  const confirmed = window.confirm(
    `确认永久删除「${scene.scene_name}」这段导演场景历史吗？`,
  );
  if (confirmed) {
    await store.deleteHistoryScene(scene.session_id, props.userUuid);
  }
};

const formatHistoryTime = (value) => {
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) {
    return value || '';
  }
  return date.toLocaleString('zh-CN', {
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
  });
};

const queueCurrent = async () => {
  if (!store.queueEvent(input.value)) {
    return;
  }
  input.value = '';
  await nextTick();
  inputRef.value?.focus();
};

const send = async () => {
  if (inputSizeError.value) { store.error = inputSizeError.value; return; }
  if (!input.value.trim() && !store.queuedEvents.length) {
    return;
  }
  const text = input.value;
  input.value = '';
  await store.sendTurn(
    text,
    props.ttsEnabled && props.voiceEnabled,
  );
  emit('usage-changed');
};

const handleKeydown = async (event) => {
  if (event.isComposing || isComposing.value || event.keyCode === 229) {
    return;
  }
  if (event.key === 'Enter' && !event.shiftKey) {
    event.preventDefault();
    await send();
  }
};

onMounted(() => store.init(props.userUuid));
</script>

<template>
  <div class="director-shell">
    <template v-if="store.isRestoring && !store.sessionId">
      <section class="director-restore-card">
        <p class="section-kicker">Director History</p>
        <h2>正在恢复上次场景…</h2>
        <p>正在重建共享时间线与各角色上下文。</p>
      </section>
    </template>

    <template v-else-if="!store.sessionId">
      <section class="director-setup-card">
        <div class="section-heading">
          <div>
            <p class="section-kicker">Scene Location</p>
            <h2>选择场景地点</h2>
          </div>
          <span>{{ store.templates.length }} 个预设</span>
        </div>
        <div class="scene-source-tabs">
          <button
            type="button"
            :class="{ active: store.sceneSource === 'preset' }"
            @click="store.setSceneSource('preset')"
          >
            常见场景
          </button>
          <button
            type="button"
            :class="{ active: store.sceneSource === 'custom' }"
            @click="store.setSceneSource('custom')"
          >
            自定义场景
          </button>
        </div>

        <template v-if="store.sceneSource === 'preset'">
          <div class="template-grid">
            <button
              v-for="template in store.templates"
              :key="template.template_id"
              type="button"
              :class="['template-option', { active: store.selectedTemplateId === template.template_id }]"
              @click="store.setTemplate(template.template_id)"
            >
              <strong>{{ template.name }}</strong>
              <span>{{ template.description }}</span>
            </button>
          </div>
          <div v-if="selectedTemplate" class="initial-state">
            <span>{{ selectedTemplate.initial_state.location }}</span>
            <span v-if="selectedTemplate.initial_state.sub_location">{{ selectedTemplate.initial_state.sub_location }}</span>
            <span v-if="selectedTemplate.initial_state.time">{{ selectedTemplate.initial_state.time }}</span>
            <span v-if="selectedTemplate.initial_state.weather">{{ selectedTemplate.initial_state.weather }}</span>
          </div>
        </template>

        <div v-else class="custom-scene-form">
          <label class="wide-field">
            <span>场景名称</span>
            <input v-model="store.customScene.name" type="text" placeholder="例如：雨后的河边" />
          </label>
          <label>
            <span>地点 *</span>
            <input v-model="store.customScene.location" type="text" placeholder="例如：河边" />
          </label>
          <label>
            <span>具体位置</span>
            <input v-model="store.customScene.subLocation" type="text" placeholder="例如：堤岸步道" />
          </label>
          <label>
            <span>时间</span>
            <input v-model="store.customScene.time" type="text" placeholder="例如：黄昏" />
          </label>
          <label>
            <span>天气</span>
            <input v-model="store.customScene.weather" type="text" placeholder="例如：小雨刚停" />
          </label>
          <label>
            <span>光线</span>
            <input v-model="store.customScene.lighting" type="text" placeholder="例如：路灯刚刚亮起" />
          </label>
          <label>
            <span>氛围</span>
            <input v-model="store.customScene.atmosphere" type="text" placeholder="例如：安静、放松" />
          </label>
          <label class="wide-field">
            <span>环境声</span>
            <input v-model="store.customScene.ambientSound" type="text" placeholder="例如：河水声和远处的车声" />
          </label>
          <label class="wide-field">
            <span>场景物品</span>
            <input v-model="store.customScene.props" type="text" placeholder="用逗号分隔，例如：长椅、自动贩卖机、雨伞" />
          </label>
          <label class="wide-field">
            <span>开场环境描述</span>
            <textarea v-model="store.customScene.openingNarration" rows="2" placeholder="场景开始时首先展示的环境旁白，可留空。"></textarea>
          </label>
        </div>

        <label class="story-outline-field">
          <span>剧情大纲（可选）</span>
          <textarea
            v-model="store.storyOutline"
            rows="3"
            placeholder="例如：训练结束后偶遇，逐渐聊到下一场比赛。留空则由角色和事件自由发展。"
          ></textarea>
          <small>大纲只引导演员调度，不是必须逐项执行的固定剧本。</small>
        </label>
      </section>

      <section class="director-setup-card">
        <div class="section-heading">
          <div>
            <p class="section-kicker">Cast</p>
            <h2>选择参加角色</h2>
            <p class="cast-help">可同时选择 1～{{ maxParticipants }} 位；点击角色可以选择或取消。</p>
          </div>
          <span>{{ store.selectedCharacterNames.length }}/{{ maxParticipants }}</span>
        </div>
        <input
          v-model="characterFilter"
          class="director-search"
          type="text"
          placeholder="搜索角色"
        />
        <div class="director-character-list">
          <button
            v-for="name in filteredCharacters"
            :key="name"
            type="button"
            :class="['director-character', { active: store.selectedCharacterNames.includes(name) }]"
            @click="toggleCharacter(name)"
          >
            <span>{{ name }}</span>
            <span>{{ store.selectedCharacterNames.includes(name) ? '已选择' : '加入场景' }}</span>
          </button>
        </div>
        <button
          type="button"
          class="create-scene-button"
          :disabled="!canCreateScene"
          @click="createScene"
        >
          {{ store.isLoading ? '正在创建…' : '开始导演场景' }}
        </button>
        <p v-if="store.error" class="director-error">{{ store.error }}</p>
      </section>

      <section class="director-history-card">
        <div class="section-heading history-heading">
          <div>
            <p class="section-kicker">Director History</p>
            <h2>场景历史</h2>
            <p class="cast-help">完整场景保存在当前浏览器；即使服务重启，也可以从这里继续。</p>
          </div>
          <button
            type="button"
            class="history-refresh-button"
            :disabled="store.isHistoryLoading"
            @click="store.refreshHistory(userUuid)"
          >
            {{ store.isHistoryLoading ? '读取中…' : '刷新' }}
          </button>
        </div>
        <p v-if="store.historyError" class="director-error">{{ store.historyError }}</p>
        <p v-if="store.cacheWarning" class="director-error">{{ store.cacheWarning }}</p>
        <div v-if="store.historyScenes.length" class="history-grid">
          <article v-for="scene in store.historyScenes" :key="scene.session_id" class="history-item">
            <div class="history-item-main">
              <div class="history-title-line">
                <strong>{{ scene.scene_name }}</strong>
                <span>第 {{ scene.turn_index }} 轮</span>
              </div>
              <p>{{ scene.character_names.join('、') }}</p>
              <div class="history-meta">
                <span>{{ scene.location }}</span>
                <span v-if="scene.time">{{ scene.time }}</span>
                <span>{{ formatHistoryTime(scene.updated_at) }}</span>
              </div>
              <p v-if="scene.preview" class="history-preview">{{ scene.preview }}</p>
            </div>
            <div class="history-actions">
              <button type="button" class="history-resume" @click="resumeScene(scene.session_id)">继续场景</button>
              <button type="button" class="history-delete" @click="deleteHistoryScene(scene)">删除</button>
            </div>
          </article>
        </div>
        <div v-else-if="!store.isHistoryLoading" class="history-empty">还没有可以恢复的导演场景。</div>
        <button v-if="store.hasMoreHistory" type="button" class="history-refresh-button"
          @click="store.showMoreHistory">显示更多场景</button>
      </section>
    </template>

    <template v-else>
      <section class="scene-toolbar">
        <div>
          <p class="section-kicker">Director Session · Turn {{ store.turnIndex }}</p>
          <h2>{{ store.activeTemplate?.name || selectedTemplate?.name || '导演场景' }}</h2>
          <div class="cast-line">
            <span v-for="participant in store.participants" :key="participant.actor.actor_id">
              {{ participant.actor.display_name }}
            </span>
          </div>
        </div>
        <div class="scene-export-tools">
          <div class="history-actions">
            <button type="button" class="history-resume" :disabled="store.isLoading || !store.events.length" @click="exportScene(true)">复制 Markdown</button>
            <button type="button" class="history-resume" :disabled="store.isLoading || !store.events.length" @click="exportScene(false)">下载 Markdown</button>
            <button type="button" class="reset-scene-button" :disabled="store.isLoading || store.isRestoring" @click="store.resetScene">结束场景</button>
          </div>
          <p v-if="exportNotice" role="status" class="cast-help">{{ exportNotice }}</p>
        </div>
      </section>

      <section class="scene-state-card">
        <span v-for="item in stateItems" :key="item.label" class="scene-state-item">
          <small>{{ item.label }}</small>
          {{ item.value }}
        </span>
      </section>

      <section class="scene-timeline">
        <div v-if="!store.events.length" class="director-empty">场景尚未开始。</div>
        <template v-for="event in timelineRows" :key="event.key">
        <MemoryCheckpoint
          v-if="event.kind === 'memory'"
          :checkpoint="event.checkpoint"
          :location-known="event.locationKnown"
          :active="event.checkpoint.checkpoint_id === store.contextCheckpoint?.checkpoint_id"
          scene
        />
        <article
          v-else
          :class="['scene-message', event.event_type]"
        >
          <header>
            <strong>{{ eventActorName(event) }}</strong>
            <span>{{ eventKind(event) }}</span>
          </header>
          <div
            v-if="event.action && event.action !== '无'"
            class="scene-action"
          >
            {{ event.action }}
          </div>
          <p v-if="event.dialogue || event.content">{{ event.dialogue || event.content }}</p>
          <button
            v-if="!store.archiveReadOnly && event.event_id === latestCharacterReplyId"
            type="button"
            class="regenerate-reply-button"
            :disabled="store.isLoading"
            @click="regenerateReply(event)"
          >
            {{
              store.regeneratingEventId === event.event_id
                ? '正在重新生成…'
                : store.isLoading
                  ? '正在生成…'
                  : '重新生成这条回复'
            }}
          </button>
          <div
            v-if="props.ttsEnabled && event.event_type === 'character_reply' && event.voice?.job_id"
            class="director-message-audio"
          >
            <JobAudioButton
              v-if="event.voice.status === 'ready'"
              :key="event.voice.job_id"
              :job-id="event.voice.job_id"
              @error="store.error = $event"
            />
            <span v-else>{{ voiceStatusText(event) }}</span>
          </div>
        </article>
        </template>
        <div v-if="store.isLoading" class="director-working">
          {{
            store.regeneratingEventId
              ? '正在重新生成角色回复…'
              : store.compactionStatus || '导演正在整理场景并安排角色回应…'
          }}
        </div>
      </section>

      <div v-if="store.archiveReadOnly" class="director-hint">
        <p role="status">{{ store.cacheWarning }}</p>
        <button v-if="!store.isRestoring" type="button" class="history-resume"
          @click="resumeScene(store.sessionId)">重新连接</button>
        <button v-if="store.archiveConflict" type="button" class="history-resume"
          :disabled="store.isRestoring" @click="store.continueLocalCopy">按本机进度另存并继续</button>
      </div>
      <section v-else class="director-composer">
        <div class="director-mode-tabs">
          <button
            v-for="mode in inputModes"
            :key="mode.value"
            type="button"
            :class="{ active: store.inputMode === mode.value }"
            :disabled="store.isLoading"
            @click="store.setInputMode(mode.value)"
          >
            {{ mode.label }}
          </button>
        </div>
        <div v-if="store.queuedEvents.length" class="director-queue">
          <div v-for="event in store.queuedEvents" :key="event.id">
            <span>{{ DIALOGUE_INPUT_MODES[event.inputMode].shortLabel }}</span>
            <p>{{ event.content }}</p>
            <button type="button" @click="store.removeQueuedEvent(event.id)">×</button>
          </div>
          <button type="button" class="clear-queue" @click="store.clearQueuedEvents">清空待发送</button>
        </div>
        <div class="director-input-row">
          <textarea
            ref="inputRef"
            v-model="input"
            :aria-invalid="Boolean(inputSizeError)"
            rows="3"
            :placeholder="DIALOGUE_INPUT_MODES[store.inputMode].placeholder"
            :disabled="store.isLoading"
            @keydown="handleKeydown"
            @compositionstart="isComposing = true"
            @compositionend="isComposing = false"
          ></textarea>
          <div>
            <button type="button" :disabled="store.isLoading || !input.trim() || Boolean(inputSizeError)" @click="queueCurrent">加入</button>
            <button
              type="button"
              class="director-send"
              :disabled="store.isLoading || (!input.trim() && !store.queuedEvents.length) || Boolean(inputSizeError)"
              @click="send"
            >
              发送
            </button>
          </div>
        </div>
        <p :class="inputSizeError ? 'director-error' : 'director-hint'">{{ inputChars.toLocaleString() }} / {{ MAX_INPUT_CHARS.toLocaleString() }} 字符（含待发送事件）</p>
        <p v-if="inputSizeError" class="director-error" role="alert">{{ inputSizeError }}</p>
        <p v-if="store.error" class="director-error">{{ store.error }}</p>
        <p v-else class="director-hint">导演通常安排 1 位角色回应，确有互动需要时最多调度 {{ maxSpeakers }} 位；后发言者能听到前一位的公开发言。</p>
        <p v-if="store.historyError" class="director-error">{{ store.historyError }}</p>
        <p v-if="store.cacheWarning" class="director-error">{{ store.cacheWarning }}</p>
      </section>
    </template>
  </div>
</template>

<style scoped>
.director-shell {
  position: relative;
  z-index: 1;
  display: grid;
  grid-template-columns: minmax(0, 1fr) minmax(300px, 0.75fr);
  gap: 24px;
}

.director-setup-card,
.director-history-card,
.director-restore-card,
.scene-toolbar,
.scene-state-card,
.scene-timeline,
.director-composer {
  border: 1px solid var(--border);
  border-radius: 22px;
  background: var(--panel);
  box-shadow: var(--shadow);
}

.director-setup-card {
  padding: 22px;
}

.director-history-card,
.director-restore-card {
  grid-column: 1 / -1;
  padding: 22px;
}

.director-restore-card {
  min-height: 180px;
  text-align: center;
}

.director-restore-card h2 {
  margin: 22px 0 8px;
}

.director-restore-card > p:last-child {
  color: var(--muted);
}

.section-heading,
.scene-toolbar {
  display: flex;
  justify-content: space-between;
  align-items: flex-start;
  gap: 18px;
}

.section-heading {
  margin-bottom: 16px;
}

.section-heading h2,
.scene-toolbar h2 {
  margin: 0;
}

.section-heading > span {
  color: var(--muted);
  font-size: 12px;
}

.section-kicker {
  margin: 0 0 5px;
  color: var(--accent);
  font-size: 11px;
  letter-spacing: 0.16em;
  text-transform: uppercase;
}

.template-grid,
.director-character-list {
  display: grid;
  gap: 9px;
}

.template-grid {
  grid-template-columns: repeat(2, minmax(0, 1fr));
}

.scene-source-tabs {
  display: flex;
  gap: 8px;
  margin-bottom: 14px;
}

.scene-source-tabs button {
  padding: 8px 13px;
  border: 1px solid var(--border);
  border-radius: 999px;
  background: #fff;
  color: var(--muted);
}

.scene-source-tabs button.active {
  border-color: var(--accent);
  background: rgba(26, 111, 107, 0.1);
  color: var(--accent-strong);
}

.template-option,
.director-character {
  border: 1px solid var(--border);
  border-radius: 14px;
  background: #fff;
  color: var(--text);
  cursor: pointer;
  text-align: left;
}

.template-option {
  display: grid;
  gap: 5px;
  padding: 13px;
}

.template-option span {
  color: var(--muted);
  font-size: 12px;
  line-height: 1.55;
}

.template-option.active,
.director-character.active {
  border-color: var(--accent);
  background: rgba(26, 111, 107, 0.1);
}

.initial-state,
.cast-line {
  display: flex;
  flex-wrap: wrap;
  gap: 7px;
  margin-top: 14px;
}

.initial-state span,
.cast-line span {
  padding: 4px 9px;
  border-radius: 999px;
  background: var(--panel-strong);
  color: var(--accent-strong);
  font-size: 11px;
}

.custom-scene-form {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 10px;
}

.custom-scene-form label,
.story-outline-field {
  display: grid;
  gap: 5px;
  color: var(--muted);
  font-size: 12px;
}

.custom-scene-form .wide-field {
  grid-column: 1 / -1;
}

.custom-scene-form input,
.custom-scene-form textarea,
.story-outline-field textarea {
  box-sizing: border-box;
  width: 100%;
  padding: 10px 11px;
  border: 1px solid var(--border);
  border-radius: 11px;
  background: #fff;
  color: var(--text);
  font: inherit;
  resize: vertical;
}

.story-outline-field {
  margin-top: 16px;
  padding-top: 14px;
  border-top: 1px solid var(--border);
}

.story-outline-field > span {
  color: var(--text);
  font-weight: 600;
}

.story-outline-field small,
.cast-help {
  color: var(--muted);
  font-size: 11px;
  line-height: 1.5;
}

.cast-help {
  margin: 5px 0 0;
}

.history-heading {
  align-items: center;
}

.history-refresh-button {
  padding: 8px 13px;
  border: 1px solid var(--border);
  border-radius: 999px;
  background: #fff;
  color: var(--accent-strong);
}

.history-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 10px;
}

.history-item {
  display: grid;
  grid-template-columns: minmax(0, 1fr) auto;
  gap: 14px;
  padding: 14px;
  border: 1px solid var(--border);
  border-radius: 14px;
  background: #fff;
}

.history-title-line,
.history-meta {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 7px;
}

.history-title-line {
  justify-content: space-between;
}

.history-title-line > span,
.history-meta span {
  color: var(--muted);
  font-size: 11px;
}

.history-item-main > p {
  margin: 6px 0;
  color: var(--accent-strong);
  font-size: 12px;
}

.history-item-main .history-preview {
  overflow: hidden;
  margin-top: 8px;
  color: var(--muted);
  text-overflow: ellipsis;
  white-space: nowrap;
}

.history-actions {
  display: flex;
  flex-direction: column;
  justify-content: center;
  gap: 7px;
}

.history-actions button {
  padding: 7px 10px;
  border-radius: 10px;
  background: #fff;
  font-size: 11px;
}

.history-resume {
  border: 1px solid var(--accent);
  color: var(--accent-strong);
}

.history-delete {
  border: 1px solid var(--border);
  color: #a14b43;
}

.history-empty {
  padding: 28px;
  color: var(--muted);
  text-align: center;
}

.director-search {
  width: 100%;
  box-sizing: border-box;
  margin-bottom: 10px;
  padding: 10px 12px;
  border: 1px solid var(--border);
  border-radius: 12px;
}

.director-character-list {
  max-height: 330px;
  overflow: auto;
}

.director-character {
  display: flex;
  justify-content: space-between;
  padding: 10px 12px;
}

.director-character span:last-child {
  color: var(--muted);
  font-size: 11px;
}

.create-scene-button,
.director-send {
  border: 0;
  background: var(--accent-warm);
  color: #fff;
  font-weight: 600;
}

.create-scene-button {
  width: 100%;
  margin-top: 14px;
  padding: 12px;
  border-radius: 13px;
}

button:disabled {
  cursor: not-allowed;
  opacity: 0.55;
}

.scene-toolbar {
  grid-column: 1 / -1;
  padding: 18px 22px;
  flex-wrap: wrap;
}

.scene-export-tools {
  max-width: 100%;
}

.scene-export-tools .history-actions {
  flex-wrap: wrap;
}

.reset-scene-button {
  padding: 7px 12px;
  border: 1px solid var(--border);
  border-radius: 999px;
  background: #fff;
  color: #a14b43;
}

.scene-state-card {
  display: flex;
  flex-wrap: wrap;
  grid-column: 1 / -1;
  gap: 10px;
  padding: 13px 18px;
}

.scene-state-item {
  display: flex;
  gap: 6px;
  padding: 6px 10px;
  border-radius: 10px;
  background: var(--panel-strong);
  font-size: 12px;
}

.scene-state-item small {
  color: var(--muted);
}

.scene-timeline {
  min-height: 460px;
  max-height: 66vh;
  overflow: auto;
  padding: 20px;
}

.scene-message {
  margin-bottom: 12px;
  padding: 12px 14px;
  border: 1px solid rgba(26, 111, 107, 0.18);
  border-radius: 14px;
  background: rgba(26, 111, 107, 0.07);
}

.scene-message.dialogue,
.scene-message.action {
  border-color: var(--border);
  background: #fff;
}

.scene-message.narration,
.scene-message.scene_event,
.scene-message.scene_change {
  border-color: rgba(84, 109, 140, 0.25);
  background: rgba(84, 109, 140, 0.08);
}

.scene-message header {
  display: flex;
  justify-content: space-between;
  margin-bottom: 6px;
  color: var(--accent-strong);
  font-size: 12px;
}

.scene-message header span {
  color: var(--muted);
}

.scene-message p,
.scene-action {
  margin: 0;
  font-size: 14px;
  line-height: 1.65;
}

.scene-action {
  margin-bottom: 5px;
  color: var(--muted);
  font-style: italic;
}

.director-message-audio {
  display: flex;
  align-items: center;
  gap: 9px;
  margin-top: 10px;
  color: var(--muted);
  font-size: 12px;
}

.director-message-audio button {
  padding: 7px 11px;
  border: 1px solid rgba(26, 111, 107, 0.3);
  border-radius: 999px;
  background: #fff;
  color: var(--accent-strong);
}

.regenerate-reply-button {
  margin-top: 10px;
  padding: 7px 12px;
  border: 1px solid var(--border);
  border-radius: 999px;
  background: #fff;
  color: var(--accent-strong);
  cursor: pointer;
  font: inherit;
  font-size: 12px;
}

.regenerate-reply-button:disabled {
  cursor: wait;
  opacity: 0.6;
}

.director-working,
.director-empty {
  padding: 30px;
  color: var(--muted);
  text-align: center;
}

.director-composer {
  align-self: start;
  padding: 18px;
}

.director-mode-tabs {
  display: flex;
  flex-wrap: wrap;
  gap: 7px;
  margin-bottom: 11px;
}

.director-mode-tabs button,
.director-input-row button {
  padding: 7px 11px;
  border: 1px solid var(--border);
  border-radius: 11px;
  background: #fff;
  color: var(--muted);
}

.director-mode-tabs button.active {
  border-color: var(--accent);
  background: rgba(26, 111, 107, 0.12);
  color: var(--accent-strong);
}

.director-queue {
  display: grid;
  gap: 6px;
  margin-bottom: 10px;
  padding: 10px;
  border-radius: 12px;
  background: rgba(26, 111, 107, 0.06);
}

.director-queue > div {
  display: grid;
  grid-template-columns: auto 1fr auto;
  align-items: center;
  gap: 7px;
}

.director-queue span {
  color: var(--accent-strong);
  font-size: 11px;
}

.director-queue p {
  overflow: hidden;
  margin: 0;
  font-size: 12px;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.director-queue button {
  border: 0;
  background: transparent;
  color: var(--muted);
}

.director-queue .clear-queue {
  justify-self: end;
  color: var(--accent-strong);
  font-size: 11px;
}

.director-input-row {
  display: grid;
  grid-template-columns: 1fr auto;
  gap: 9px;
}

.director-input-row textarea {
  box-sizing: border-box;
  width: 100%;
  padding: 11px;
  border: 1px solid var(--border);
  border-radius: 12px;
  font: inherit;
  resize: vertical;
}

.director-input-row > div {
  display: flex;
  flex-direction: column;
  gap: 7px;
}

.director-input-row button {
  flex: 1;
  min-width: 66px;
}

.director-input-row .director-send {
  border-color: transparent;
  color: #fff;
}

.director-hint,
.director-error {
  margin: 9px 0 0;
  font-size: 11px;
  line-height: 1.5;
}

.director-hint {
  color: var(--muted);
}

.director-error {
  color: #c0483d;
}

@media (max-width: 900px) {
  .director-shell {
    grid-template-columns: 1fr;
  }

  .custom-scene-form {
    grid-template-columns: 1fr;
  }

  .template-grid {
    grid-template-columns: 1fr;
  }

  .history-grid {
    grid-template-columns: 1fr;
  }

  .custom-scene-form .wide-field {
    grid-column: auto;
  }

  .scene-toolbar,
  .scene-state-card {
    grid-column: 1;
  }
}
</style>

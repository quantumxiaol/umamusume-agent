<script setup>
import { onBeforeUnmount, ref, watch } from 'vue';
import { fetchJobAudio } from '@/services/api';

const props = defineProps({ jobId: { type: String, required: true } });
const emit = defineEmits(['error']);
const state = ref('idle');
const labels = {
  idle: '▶ 播放日语配音',
  loading: '正在加载配音…',
  playing: '⏸ 暂停配音',
  paused: '▶ 继续播放',
  ended: '↻ 重听配音',
};
let controller;
let player;
let objectUrl;

function release() {
  controller?.abort();
  controller = null;
  if (player) {
    player.onended = player.onpause = player.onerror = null;
    player.pause();
    player.removeAttribute('src');
    player.load();
    player = null;
  }
  if (objectUrl) URL.revokeObjectURL(objectUrl);
  objectUrl = null;
  state.value = 'idle';
}

async function togglePlayback() {
  if (state.value === 'loading') return;
  if (state.value === 'playing') {
    player.pause();
    state.value = 'paused';
    return;
  }
  controller ||= new AbortController();
  const { signal } = controller;
  state.value = 'loading';
  try {
    if (!player) {
      const blob = await fetchJobAudio(props.jobId, signal);
      if (signal.aborted) return;
      objectUrl = URL.createObjectURL(blob);
      player = new Audio(objectUrl);
      player.onended = () => { state.value = 'ended'; };
      player.onpause = () => {
        if (player.paused && !player.ended) state.value = 'paused';
      };
      player.onerror = () => {
        release();
        emit('error', '配音文件无法播放。');
      };
    }
    if (player.ended) player.currentTime = 0;
    await player.play();
    if (!signal.aborted) {
      if (player.ended) state.value = 'ended';
      else state.value = player.paused ? 'paused' : 'playing';
    }
  } catch (error) {
    if (signal.aborted) return;
    if (player) state.value = player.currentTime > 0 ? 'paused' : 'idle';
    else release();
    emit('error', error.message || '配音播放失败。');
  }
}

watch(() => props.jobId, release, { flush: 'sync' });
onBeforeUnmount(release);
</script>

<template>
  <button type="button" :disabled="state === 'loading'" @click="togglePlayback">
    {{ labels[state] }}
  </button>
</template>

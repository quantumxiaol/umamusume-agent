<script setup>
import { onBeforeUnmount, ref } from 'vue';
import { fetchJobAudio } from '@/services/api';

const props = defineProps({ jobId: { type: String, required: true } });
const emit = defineEmits(['error']);
const loading = ref(false);
const controller = new AbortController();
let player;
let objectUrl;

function release() {
  player?.pause();
  player = null;
  if (objectUrl) URL.revokeObjectURL(objectUrl);
  objectUrl = null;
}

async function play() {
  loading.value = true;
  try {
    if (!player) {
      const blob = await fetchJobAudio(props.jobId, controller.signal);
      if (controller.signal.aborted) return;
      objectUrl = URL.createObjectURL(blob);
      player = new Audio(objectUrl);
      player.onended = release;
    }
    player.currentTime = 0;
    await player.play();
  } catch (error) {
    release();
    if (!controller.signal.aborted) emit('error', error.message || '配音播放失败。');
  } finally {
    loading.value = false;
  }
}

onBeforeUnmount(() => {
  controller.abort();
  release();
});
</script>

<template>
  <button type="button" :disabled="loading" @click="play">
    {{ loading ? '正在加载配音…' : '▶ 播放日语配音' }}
  </button>
</template>

<script setup>
import { computed, ref, watch } from 'vue'
import { CircleAlert, Maximize, Pause, Play, Volume2, VolumeX } from '../icons.js'

const props = defineProps({
  src: String, poster: String, captions: { type: Array, default: () => [] }, label: String,
  duration: { type: Number, default: 5 },
})
const element = ref(null)
const mediaDur = ref(0)
const effectiveDur = computed(() => Math.max(Number(props.duration) || 5, mediaDur.value || 0))
const playing = ref(false)
const position = ref(0)
const muted = ref(false)
const failure = ref(false)
const caption = computed(() => props.captions.find(cue => position.value >= cue.start && position.value < cue.end))

watch(() => props.src, () => {
  playing.value = false
  position.value = 0
  mediaDur.value = 0
  failure.value = false
})

function onMeta(event) {
  const d = event.target?.duration
  if (Number.isFinite(d) && d > 0) mediaDur.value = d
}

function toggle() {
  if (!element.value) return
  if (element.value.paused) {
    if (position.value >= effectiveDur.value - 0.05) element.value.currentTime = 0
    element.value.play().catch(() => { failure.value = true })
  } else {
    element.value.pause()
  }
}

function updatePosition(event) {
  position.value = Math.min(effectiveDur.value, event.target.currentTime)
}

function seek(event) {
  if (element.value?.readyState) element.value.currentTime = Number(event.target.value)
}
</script>

<template>
  <div class="shot-preview">
    <div class="video-frame">
      <video :key="src" ref="element" :src="src" :poster="poster" :muted="muted" preload="metadata"
        playsinline :aria-label="label" @loadedmetadata="onMeta" @timeupdate="updatePosition"
        @play="playing = true" @pause="playing = false" @ended="playing = false"
        @error="failure = true" @click="toggle" />
      <button v-if="!playing && !failure" class="big-play" type="button" aria-label="播放" @click="toggle">
        <Play :size="22" fill="currentColor" />
      </button>
      <div v-if="failure" class="video-failure"><CircleAlert :size="16" /> 视频暂时无法播放</div>
      <span v-if="caption" class="preview-caption">{{ caption.text }}</span>
    </div>
    <div class="player-controls">
      <button class="player-button" type="button" :aria-label="playing ? '暂停' : '播放'" @click="toggle">
        <Pause v-if="playing" :size="14" /><Play v-else :size="14" />
      </button>
      <span class="timecode">{{ position.toFixed(2) }} <small>/ {{ effectiveDur.toFixed(2) }}</small></span>
      <input type="range" min="0" :max="effectiveDur" step=".01" aria-label="播放进度" :value="position" @input="seek" />
      <button class="player-button" type="button" :aria-label="muted ? '取消静音' : '静音'" @click="muted = !muted">
        <VolumeX v-if="muted" :size="15" /><Volume2 v-else :size="15" />
      </button>
      <button class="player-button" type="button" aria-label="全屏" @click="element?.requestFullscreen?.()">
        <Maximize :size="14" />
      </button>
    </div>
  </div>
</template>

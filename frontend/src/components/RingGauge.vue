<script setup>
import { computed } from 'vue'

const props = defineProps({
  label: { type: String, required: true },
  value: { type: Number, default: 0 },
  display: { type: String, default: '' },
  tone: { type: String, default: 'blue' }, // blue | indigo | green | lime | amber
})

const palette = {
  blue: { track: '#dbeafe', stroke: '#3b82f6', text: '#2563eb' },
  indigo: { track: '#e0e7ff', stroke: '#6366f1', text: '#4f46e5' },
  green: { track: '#dcfce7', stroke: '#22c55e', text: '#16a34a' },
  lime: { track: '#ecfccb', stroke: '#84cc16', text: '#65a30d' },
  amber: { track: '#fef3c7', stroke: '#f59e0b', text: '#d97706' },
}

const colors = computed(() => palette[props.tone] || palette.blue)
const clamped = computed(() => Math.max(0, Math.min(100, Number(props.value) || 0)))
const radius = 25
const circumference = 2 * Math.PI * radius
const dashOffset = computed(() => circumference * (1 - clamped.value / 100))
const textValue = computed(() => props.display || `${Math.round(clamped.value)}%`)
</script>

<template>
  <div class="ring-gauge" :title="`${label}: ${textValue}`">
    <svg viewBox="0 0 64 64" class="ring-gauge-svg">
      <circle
        cx="32"
        cy="32"
        :r="radius"
        fill="none"
        :stroke="colors.track"
        stroke-width="4.2"
      />
      <circle
        cx="32"
        cy="32"
        :r="radius"
        fill="none"
        :stroke="colors.stroke"
        stroke-width="4.2"
        stroke-linecap="round"
        :stroke-dasharray="circumference"
        :stroke-dashoffset="dashOffset"
        transform="rotate(-90 32 32)"
        class="ring-gauge-arc"
      />
    </svg>
    <div class="ring-gauge-center">
      <span class="ring-gauge-label">{{ label }}</span>
      <strong class="ring-gauge-val" :style="{ color: colors.text }">{{ textValue }}</strong>
    </div>
  </div>
</template>

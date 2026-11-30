<script setup>
import { computed, onMounted, ref } from 'vue'
import { Check, Copy, Database, HardDrive, Layers3, LoaderCircle, RotateCcw, Server, Volume2 } from '../icons.js'

const props = defineProps({
  overview: { type: Object, default: null },
  novels: { type: Array, default: () => [] },
  loading: { type: Boolean, default: false },
})
const emit = defineEmits(['refresh'])

const activeSection = ref('all') // all | minio | scenes | voices
const copied = ref('')
const storageStats = ref(null)
const syncing = ref(false)
const syncMsg = ref('')

const scenes = computed(() => props.overview?.scenes || [])
const voices = computed(() => props.overview?.voices || [])

async function fetchStorage() {
  try {
    const r = await fetch('/api/storage')
    if (r.ok) storageStats.value = await r.json()
  } catch {
    storageStats.value = null
  }
}

async function syncMinio() {
  if (syncing.value) return
  syncing.value = true
  syncMsg.value = ''
  try {
    const r = await fetch('/api/storage/sync', { method: 'POST' })
    const data = await r.json()
    if (data.stats) storageStats.value = data.stats
    syncMsg.value = data.ok
      ? `同步完成：新上传 ${data.uploaded} 个对象，跳过 ${data.skipped} 个已存在对象（共 ${data.totalMB} MB）`
      : (data.error || '同步失败，请确认 Docker MinIO 容器已启动')
  } catch (err) {
    syncMsg.value = err.message || '同步请求失败'
  } finally {
    syncing.value = false
  }
}

async function openPresigned(key) {
  try {
    const r = await fetch(`/api/storage/presign?key=${encodeURIComponent(key)}`)
    const data = await r.json()
    if (data.url) window.open(data.url, '_blank', 'noopener')
  } catch {
    // ignore
  }
}

function copyId(val) {
  if (!navigator.clipboard) return
  navigator.clipboard.writeText(val).then(() => {
    copied.value = val
    window.setTimeout(() => { if (copied.value === val) copied.value = '' }, 1500)
  }).catch(() => {})
}

const fmtSize = bytes => !bytes ? '' : bytes >= 1024 * 1024 ? `${(bytes / 1024 / 1024).toFixed(1)} MB` : `${Math.max(1, Math.round(bytes / 1024))} KB`

onMounted(fetchStorage)
</script>

<template>
  <div class="cloud-main">
    <section class="panel action-card">
      <div class="action-card-row">
        <div>
          <h2 style="font-size: 16px; font-weight: 800; color: var(--ink-strong);">云对象存储 (MinIO S3) 与多模态资产中心</h2>
          <p style="font-size: 12.5px; color: var(--muted); margin-top: 3px;">
            统一管理 MinIO 对象存储桶、固定场景空镜（ref_image_2）与角色演戏声纹 WAV 母带（ref_audio_1）。
          </p>
        </div>
        <div class="filter-bar">
          <div class="filter-pills">
            <button type="button" class="filter-pill" :class="{ active: activeSection === 'all' }" @click="activeSection = 'all'">全部</button>
            <button type="button" class="filter-pill" :class="{ active: activeSection === 'minio' }" @click="activeSection = 'minio'">MinIO 存储桶</button>
            <button type="button" class="filter-pill" :class="{ active: activeSection === 'scenes' }" @click="activeSection = 'scenes'">场景空镜 ({{ scenes.length }})</button>
            <button type="button" class="filter-pill" :class="{ active: activeSection === 'voices' }" @click="activeSection = 'voices'">声纹母带 ({{ voices.length }})</button>
          </div>
          <button type="button" class="btn btn-outline btn-sm" @click="emit('refresh'); fetchStorage()">
            <RotateCcw :size="13" :class="{ spin: loading }" /> 刷新
          </button>
        </div>
      </div>
    </section>

    <!-- MinIO S3 Object Storage Panel -->
    <section v-if="activeSection === 'all' || activeSection === 'minio'" class="panel" style="padding: 18px 20px; display: grid; gap: 14px;">
      <div style="display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center; gap: 10px;">
        <div style="display: flex; align-items: center; gap: 8px; flex-wrap: wrap;">
          <Database :size="16" style="color: var(--accent);" />
          <strong style="font-size: 14.5px; color: var(--ink-strong);">MinIO 对象存储（S3 兼容 · 存算分离）</strong>
          <span class="pill" :class="storageStats?.online ? 'pill-green' : 'pill-amber'">
            {{ storageStats?.online ? `在线 · 桶 ${storageStats.bucket}` : '本地磁盘降级模式' }}
          </span>
        </div>
        <div style="display: flex; flex-wrap: wrap; gap: 8px;">
          <a v-if="storageStats?.consoleUrl" :href="storageStats.consoleUrl" target="_blank" rel="noopener" class="btn btn-outline btn-sm">
            <Server :size="13" /> 打开 MinIO 控制台
          </a>
          <button type="button" class="btn btn-primary btn-sm" :disabled="syncing" @click="syncMinio">
            <LoaderCircle v-if="syncing" :size="13" class="spin" />
            <HardDrive v-else :size="13" />
            {{ syncing ? '正在同步到 MinIO…' : '一键同步本地资产至 MinIO' }}
          </button>
        </div>
      </div>

      <p v-if="syncMsg" class="gen-note" style="margin: 0;">{{ syncMsg }}</p>

      <div v-if="storageStats" class="qa-engine-grid" style="grid-template-columns: repeat(4, minmax(0, 1fr));">
        <div class="qa-engine-card">
          <div style="font-size: 11.5px; color: var(--muted);">视频成片对象 (MP4)</div>
          <strong class="tabular" style="font-size: 18px; color: var(--ink-strong); display: block; margin-top: 4px;">
            {{ storageStats.categories?.videos?.count ?? 0 }} 个 · {{ storageStats.categories?.videos?.mb ?? 0 }} MB
          </strong>
        </div>
        <div class="qa-engine-card">
          <div style="font-size: 11.5px; color: var(--muted);">固定场景底图 (PNG)</div>
          <strong class="tabular" style="font-size: 18px; color: var(--accent); display: block; margin-top: 4px;">
            {{ storageStats.categories?.scenes?.count ?? 0 }} 张 · {{ storageStats.categories?.scenes?.mb ?? 0 }} MB
          </strong>
        </div>
        <div class="qa-engine-card">
          <div style="font-size: 11.5px; color: var(--muted);">角色参考立绘</div>
          <strong class="tabular" style="font-size: 18px; color: var(--indigo); display: block; margin-top: 4px;">
            {{ storageStats.categories?.characters?.count ?? 0 }} 张 · {{ storageStats.categories?.characters?.mb ?? 0 }} MB
          </strong>
        </div>
        <div class="qa-engine-card">
          <div style="font-size: 11.5px; color: var(--muted);">演戏声纹母带 (WAV)</div>
          <strong class="tabular" style="font-size: 18px; color: var(--success); display: block; margin-top: 4px;">
            {{ storageStats.categories?.voices?.count ?? 0 }} 份 · {{ storageStats.categories?.voices?.mb ?? 0 }} MB
          </strong>
        </div>
      </div>

      <div v-if="storageStats?.recentObjects?.length" style="display: grid; gap: 6px;">
        <div style="font-size: 12px; font-weight: 700; color: var(--muted);">最近同步的 S3 对象（点击可生成 Pre-signed 签名直链播放/下载）</div>
        <div style="display: grid; gap: 5px; max-height: 210px; overflow: auto;">
          <div
            v-for="obj in storageStats.recentObjects"
            :key="obj.key"
            style="display: flex; align-items: center; justify-content: space-between; gap: 10px; padding: 7px 11px; border-radius: 8px; background: var(--surface-2); border: 1px solid var(--line); font-size: 12px;"
          >
            <span class="mono" style="overflow: hidden; text-overflow: ellipsis; white-space: nowrap; color: var(--ink-strong);">{{ obj.key }}</span>
            <div style="display: inline-flex; align-items: center; gap: 10px; flex-shrink: 0;">
              <span class="pill" style="font-size: 10.5px;">{{ obj.category }}</span>
              <span class="tabular" style="color: var(--muted);">{{ fmtSize(obj.sizeBytes) }}</span>
              <button type="button" class="btn-text" @click="openPresigned(obj.key)">签名直链</button>
            </div>
          </div>
        </div>
      </div>
    </section>

    <!-- Fixed Scene Plates Gallery -->
    <section v-if="activeSection === 'all' || activeSection === 'scenes'" class="panel" style="padding: 18px 20px;">
      <div class="portal-asset-box-head" style="margin-bottom: 14px;">
        <strong><Layers3 :size="16" style="color: var(--accent);" /> 固定场景空镜库（Z-Image-Turbo 自动/手动沉淀）</strong>
        <span class="pill pill-blue">{{ scenes.length }} 张底图</span>
      </div>

      <div v-if="!scenes.length" class="market-empty-box">
        暂无固定场景底图。运行 v5 全自动流水线时，系统将根据分镜申报的 scenes 自动调用 Z-Image-Turbo 生成并存入此处。
      </div>
      <div v-else class="asset-scene-grid">
        <article v-for="sc in scenes" :key="sc.novelId + sc.id" class="asset-scene-card">
          <div class="asset-scene-img">
            <img :src="sc.imageUrl" :alt="sc.id" loading="lazy" />
          </div>
          <div class="asset-scene-body">
            <div style="display: flex; align-items: center; justify-content: space-between; gap: 6px;">
              <strong class="mono" style="font-size: 13px; color: var(--ink-strong);">{{ sc.id }}</strong>
              <button type="button" class="inst-copy-btn" title="复制 sceneId" @click="copyId(sc.id)">
                <Check v-if="copied === sc.id" :size="13" style="color: var(--success);" />
                <Copy v-else :size="13" />
              </button>
            </div>
            <div style="display: flex; align-items: center; justify-content: space-between; font-size: 11.5px; color: var(--muted); margin-top: 4px;">
              <span>《{{ sc.novelTitle }}》</span>
              <span class="tabular">{{ fmtSize(sc.sizeBytes) }}</span>
            </div>
          </div>
        </article>
      </div>
    </section>

    <!-- Character Acting Voice Masters -->
    <section v-if="activeSection === 'all' || activeSection === 'voices'" class="panel" style="padding: 18px 20px;">
      <div class="portal-asset-box-head" style="margin-bottom: 14px;">
        <strong><Volume2 :size="16" style="color: var(--success);" /> 角色演戏声纹母带（H3 ref_audio_1 严禁 Edge-TTS）</strong>
        <span class="pill pill-green">{{ voices.length }} 份 WAV 母带</span>
      </div>

      <div v-if="!voices.length" class="market-empty-box">
        暂无演戏声纹母带。角色首镜开口渲染后，系统将自动截取 3–4.2s 戏剧人声 WAV 固化至此处。
      </div>
      <div v-else class="asset-voice-grid">
        <article v-for="vc in voices" :key="vc.novelId + vc.id" class="asset-voice-card">
          <div style="display: flex; align-items: center; justify-content: space-between; gap: 8px;">
            <div>
              <strong style="font-size: 14px; color: var(--ink-strong);">{{ vc.name }}</strong>
              <span class="pill pill-green" style="margin-left: 6px; font-size: 10.5px;">已锁定声纹</span>
            </div>
            <span class="mono" style="font-size: 11.5px; color: var(--muted);">{{ vc.id }}_voice.wav</span>
          </div>
          <div style="font-size: 12px; color: var(--muted); margin: 4px 0 8px;">所属项目：《{{ vc.novelTitle }}》</div>
          <audio :src="vc.voiceRefUrl" controls preload="none" style="width: 100%; height: 34px;" />
        </article>
      </div>
    </section>
  </div>
</template>

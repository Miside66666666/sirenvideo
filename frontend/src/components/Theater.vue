<script setup>
import { computed, onMounted, ref, watch } from 'vue'
import {
  ArrowDownToLine, ArrowRight, Check, Film, LoaderCircle, Play, RotateCcw, ScanLine, Sparkles,
} from '../icons.js'

const props = defineProps({
  novelId: { type: String, default: '' },
})

const loading = ref(true)
const error = ref('')
const novels = ref([])
const activeNovelId = ref(props.novelId || '')
const selectedChapterNum = ref(null)
const selectedPassageIndex = ref(null) // null = play merged full chapter MP4
const autoNext = ref(true)
const ledger = ref(null)
const playerEl = ref(null)
const mergingEp = ref(false)
const episodes = ref([])
const epNotice = ref('')

async function loadEpisodes() {
  if (!currentNovel.value?.id) return
  try {
    const res = await fetch(`/api/novels/${currentNovel.value.id}/episodes`)
    if (res.ok) {
      const data = await res.json()
      episodes.value = data.episodes || []
    }
  } catch (_) {}
}

async function exportEpisodeBundle() {
  if (mergingEp.value || !currentNovel.value?.id) return
  const readyNums = readyChapters.value.filter(c => c.ready).map(c => c.chapter)
  if (!readyNums.length) {
    epNotice.value = '当前暂无已合成完整章节视频，请先完成整章合片。'
    return
  }
  mergingEp.value = true
  epNotice.value = `正在后台导出第 ${readyNums[0]}–${readyNums[readyNums.length - 1]} 章剧场版合集…`
  try {
    const res = await fetch(`/api/novels/${currentNovel.value.id}/episodes`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        chapters: readyNums,
        title: `E_CH${readyNums[0]}_${readyNums[readyNums.length - 1]}`,
        includeTitleCards: true,
      }),
    })
    const data = await res.json()
    if (!res.ok) throw new Error(data.error || '提交剧场版合集失败')
    epNotice.value = data.message || '合集导出任务已提交。'
    await loadEpisodes()
  } catch (err) {
    epNotice.value = err?.message || '剧场版合集导出失败。'
  } finally {
    mergingEp.value = false
  }
}

const currentNovel = computed(() =>
  novels.value.find(item => item.id === activeNovelId.value) || novels.value[0] || null
)
const allChapters = computed(() => currentNovel.value?.chapters || [])
const readyChapters = computed(() =>
  allChapters.value.filter(c => c.ready || (c.passages && c.passages.length > 0))
)
const currentEpisode = computed(() =>
  allChapters.value.find(c => c.chapter === selectedChapterNum.value) || readyChapters.value[0] || null
)
const activeSourceUrl = computed(() => {
  const ep = currentEpisode.value
  if (!ep) return ''
  if (selectedPassageIndex.value != null) {
    const p = ep.passages?.find(item => item.index === selectedPassageIndex.value)
    if (p?.videoUrl) return p.videoUrl
  }
  return ep.playUrl || ep.chapterVideoUrl || ep.passages?.[0]?.videoUrl || ''
})
const currentReworkUrl = computed(() => {
  const ep = currentEpisode.value
  if (!ep) return ''
  const target = selectedPassageIndex.value != null
    ? ep.passages?.find(item => item.index === selectedPassageIndex.value)
    : ep.passages?.[0]
  return target?.reworkClipId ? `/novels/${currentNovel.value.id}/clips/${target.reworkClipId}` : ''
})

const fmtDur = sec => {
  if (sec == null || !Number.isFinite(sec)) return '—'
  const s = Math.round(sec)
  const m = Math.floor(s / 60)
  return m > 0 ? `${m}分${String(s % 60).padStart(2, '0')}秒` : `${s}秒`
}
const fmtSize = bytes => !bytes ? '' : `${(bytes / 1024 / 1024).toFixed(1)} MB`

async function load() {
  loading.value = true
  error.value = ''
  try {
    const endpoint = props.novelId ? `/api/novels/${props.novelId}/videos?onlyReady=1` : '/api/videos?onlyReady=1'
    const [res, ledRes] = await Promise.all([
      fetch(endpoint).then(r => r.json()),
      fetch('/api/ledger').then(r => r.ok ? r.json() : null).catch(() => null),
    ])
    ledger.value = ledRes
    if (props.novelId) {
      novels.value = [{
        id: res.novel.id,
        title: res.novel.title,
        readyChapters: res.readyChapters,
        totalChapters: res.totalChapters,
        chapters: res.chapters || [],
      }]
      activeNovelId.value = res.novel.id
    } else {
      novels.value = res.novels || []
      if (!activeNovelId.value && novels.value.length) {
        const withReady = novels.value.find(n => n.chapters?.length)
        activeNovelId.value = (withReady || novels.value[0]).id
      }
    }
    pickDefaultEpisode()
    await loadEpisodes()
  } catch (err) {
    error.value = err?.message || '读取追剧列表失败。'
  } finally {
    loading.value = false
  }
}

function pickDefaultEpisode() {
  const firstReady = readyChapters.value[0]
  if (firstReady) {
    selectedChapterNum.value = firstReady.chapter
    selectedPassageIndex.value = firstReady.ready ? null : firstReady.passages?.[0]?.index ?? null
  } else {
    selectedChapterNum.value = null
    selectedPassageIndex.value = null
  }
}

function pickNovel(id) {
  activeNovelId.value = id
  pickDefaultEpisode()
}

function pickChapter(chapNum) {
  selectedChapterNum.value = chapNum
  const ep = allChapters.value.find(c => c.chapter === chapNum)
  selectedPassageIndex.value = ep?.ready ? null : ep?.passages?.[0]?.index ?? null
}

function onEnded() {
  if (!autoNext.value || !currentEpisode.value) return
  if (selectedPassageIndex.value != null) {
    const list = currentEpisode.value.passages || []
    const idx = list.findIndex(p => p.index === selectedPassageIndex.value)
    if (idx >= 0 && idx + 1 < list.length) {
      selectedPassageIndex.value = list[idx + 1].index
      return
    }
  }
  const eps = readyChapters.value
  const cIdx = eps.findIndex(c => c.chapter === currentEpisode.value.chapter)
  if (cIdx >= 0 && cIdx + 1 < eps.length) {
    pickChapter(eps[cIdx + 1].chapter)
  }
}

watch(activeSourceUrl, () => {
  if (playerEl.value && autoNext.value) {
    playerEl.value.load()
  }
})

onMounted(load)
</script>

<template>
  <section class="theater-wrap" aria-label="追剧看片馆">
    <div class="theater-head">
      <div>
        <h2><Film :size="18" style="color: var(--accent);" /> 追剧看片馆 · 小说 → 章节连播</h2>
        <p>按「小说 → 第几章节」分类汇总已成片视频，支持整章连续追剧、分段切镜检查与单镜局部补拍</p>
      </div>
      <div class="theater-head-actions">
        <label class="theater-toggle">
          <input v-model="autoNext" type="checkbox" />
          <span>播完自动连播下一集</span>
        </label>
        <span v-if="ledger" class="pill pill-blue" title="模型推理内容指纹缓存命中统计">
          <Sparkles :size="12" /> 幂等缓存 {{ ledger.readyEntries }} 镜 · 复用省算力 {{ ledger.totalCacheHits }} 次
        </span>
        <button type="button" class="btn btn-primary btn-sm" :disabled="mergingEp || !readyChapters.length" @click="exportEpisodeBundle">
          <LoaderCircle v-if="mergingEp" :size="13" class="spin" />
          <Sparkles v-else :size="13" />
          一键导出剧场版合集
        </button>
        <button type="button" class="btn btn-outline btn-sm" @click="load"><RotateCcw :size="13" /> 刷新剧集</button>
      </div>
    </div>

    <div v-if="epNotice || episodes.length" class="panel" style="padding: 12px 16px; margin-bottom: 14px; display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 10px;">
      <span style="font-size: 12.5px; color: var(--ink);">{{ epNotice || `已导出 ${episodes.length} 份剧场版合集` }}</span>
      <div style="display: flex; flex-wrap: wrap; gap: 8px;">
        <a
          v-for="ep in episodes.slice(0, 4)"
          :key="ep.id"
          :href="ep.videoUrl || '#'"
          :download="ep.videoUrl ? `${ep.title || ep.id}.mp4` : undefined"
          class="pill"
          :class="ep.status === 'ready' ? 'pill-green' : ep.status === 'failed' ? 'pill-danger' : 'pill-blue'"
        >
          {{ ep.title || ep.id }} · {{ ep.status === 'ready' ? `下载 (${ep.sizeMB || '?'}MB)` : ep.status }}
        </a>
      </div>
    </div>

    <div v-if="!props.novelId && novels.length > 1" class="theater-novels">
      <button
        v-for="book in novels"
        :key="book.id"
        type="button"
        class="passage-pill"
        :class="{ active: book.id === currentNovel?.id }"
        @click="pickNovel(book.id)"
      >
        <span>《{{ book.title }}》</span>
        <span class="pill" style="padding: 1px 6px; font-size: 11px;">{{ book.chapters?.length || 0 }} 章有片</span>
      </button>
    </div>

    <div v-if="loading" class="panel" style="padding: 32px; display: flex; align-items: center; gap: 10px; color: var(--muted);">
      <LoaderCircle :size="18" class="spin" /> 正在整理各章节成片目录…
    </div>

    <div v-else-if="error" class="alert alert-error">{{ error }}</div>

    <div v-else-if="!readyChapters.length" class="panel" style="padding: 36px; text-align: center; color: var(--muted);">
      <Film :size="30" style="opacity: .45; margin-bottom: 8px;" />
      <p style="font-size: 14px; font-weight: 600; color: var(--ink);">《{{ currentNovel?.title || '当前小说' }}》暂无可追剧成片</p>
      <p style="font-size: 12.5px; margin-top: 6px;">请先到「分镜导演台」生成片段并合并章节视频后，即可在这里连播追剧。</p>
      <a v-if="currentNovel" :href="`/novels/${currentNovel.id}`" class="btn btn-primary btn-sm" style="margin-top: 14px;">
        <ArrowRight :size="14" /> 前往分镜导演台
      </a>
    </div>

    <div v-else class="theater-grid">
      <div class="theater-stage">
        <div class="theater-player-box">
          <video
            ref="playerEl"
            :key="activeSourceUrl"
            :src="activeSourceUrl"
            controls
            playsinline
            preload="metadata"
            @ended="onEnded"
          />
        </div>

        <div class="theater-ep-bar">
          <div>
            <h3>
              {{ currentNovel?.title }} · {{ currentEpisode?.label }} {{ currentEpisode?.title }}
              <span v-if="selectedPassageIndex != null" class="pill pill-blue">
                第 {{ selectedPassageIndex }} 片段
              </span>
              <span v-else class="pill pill-green">整章完整连播</span>
            </h3>
            <p class="theater-ep-meta">
              <span v-if="selectedPassageIndex == null">时长 {{ fmtDur(currentEpisode?.durationSeconds) }}</span>
              <span v-if="selectedPassageIndex == null && currentEpisode?.sizeBytes"> · {{ fmtSize(currentEpisode.sizeBytes) }}</span>
              <span> · 共 {{ currentEpisode?.completedCount }}/{{ currentEpisode?.passageCount }} 片段成片</span>
            </p>
          </div>
          <div style="display: flex; flex-wrap: wrap; gap: 8px;">
            <a v-if="currentReworkUrl" :href="currentReworkUrl" class="btn btn-primary btn-sm">
              <ScanLine :size="14" /> 单镜返工 / 局部补拍
            </a>
            <a v-if="activeSourceUrl" :href="activeSourceUrl" download class="btn btn-outline btn-sm">
              <ArrowDownToLine :size="14" /> 下载 MP4
            </a>
          </div>
        </div>

        <div v-if="currentEpisode?.passages?.length" class="theater-parts">
          <button
            v-if="currentEpisode.ready"
            type="button"
            class="theater-part-btn"
            :class="{ active: selectedPassageIndex === null }"
            @click="selectedPassageIndex = null"
          >
            <Play :size="12" /> 整章完整版（{{ fmtDur(currentEpisode.durationSeconds) }}）
          </button>
          <button
            v-for="p in currentEpisode.passages"
            :key="p.index"
            type="button"
            class="theater-part-btn"
            :class="{ active: selectedPassageIndex === p.index }"
            @click="selectedPassageIndex = p.index"
          >
            片段 {{ p.index }}（{{ fmtDur(p.durationSeconds) }}）
          </button>
        </div>
      </div>

      <aside class="theater-rail" aria-label="章节选集">
        <div class="theater-rail-head">
          <strong>{{ currentNovel?.title }} · 剧集列表</strong>
          <span class="pill pill-blue">{{ readyChapters.length }}/{{ currentNovel?.totalChapters || readyChapters.length }} 章</span>
        </div>
        <div class="theater-ep-list">
          <button
            v-for="ep in readyChapters"
            :key="ep.chapter"
            type="button"
            class="theater-ep-item"
            :class="{ active: ep.chapter === currentEpisode?.chapter }"
            @click="pickChapter(ep.chapter)"
          >
            <div class="theater-ep-item-top">
              <span class="theater-ep-num">{{ ep.label }}</span>
              <span v-if="ep.ready" style="color: var(--success); font-size: 11px; font-weight: 600; display: inline-flex; align-items: center; gap: 3px;">
                <Check :size="12" /> 整章已合 ({{ fmtDur(ep.durationSeconds) }})
              </span>
              <span v-else style="color: var(--amber); font-size: 11px; font-weight: 600;">分片 {{ ep.completedCount }}/{{ ep.passageCount }}</span>
            </div>
            <div class="theater-ep-item-title">{{ ep.title }}</div>
          </button>
        </div>
      </aside>
    </div>
  </section>
</template>

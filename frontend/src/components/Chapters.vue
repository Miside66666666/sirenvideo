<script setup>
import { computed, onMounted, onUnmounted, ref } from 'vue'
import { Activity, Check, CircleAlert, Film, LoaderCircle, Plus, RotateCcw, ScanLine, Sparkles, Trash2, X } from '../icons.js'

const props = defineProps({
  novelId: { type: String, required: true },
  characters: { type: Array, default: () => [] },
  showTasks: { type: Boolean, default: false },
})
const emit = defineEmits(['close-tasks', 'open-tasks'])

const base = `/api/novels/${props.novelId}/chapters`
const tasksUrl = `/api/novels/${props.novelId}/tasks`
const contents = ref([])
const chapter = ref(null)
const passage = ref(null)
const draft = ref(null)
const dirty = ref(false)
const agentAvailable = ref(false)
const storyModel = ref('')
const shotSeconds = ref(5)
const voices = ref([
  { id: 'yunjian', label: '云健（故事旁白男声）' },
  { id: 'yunxi', label: '云希（青年主角男声）' },
  { id: 'yunyang', label: '云扬（沉稳新闻男声）' },
  { id: 'xiaoxiao', label: '晓晓（温暖女声）' },
])
const narratorVoice = ref('yunjian')
const innerVoice = ref('yunxi')
const generation = ref(null)
const tasks = ref([])
const focusedShot = ref(null)
const mergingChapter = ref(false)
const automation = ref(null)
const automating = computed(() => automation.value?.status === 'running')
const generating = computed(() => ['queued', 'running'].includes(generation.value?.status))
let generationTimer
const filter = ref('')
const loading = ref(false)
const processing = ref(false)
const uploading = ref(false)
const videoInput = ref(null)
const busy = computed(() => processing.value || uploading.value)
const message = ref('')
const problem = ref('')
const importFailed = ref(false)
let chapterRequest = 0
let draftRequest = 0

const listed = computed(() => {
  const search = filter.value.trim().toLowerCase()
  return contents.value.filter(item => [item.number, item.label, item.title].some(value => String(value ?? '').toLowerCase().includes(search)))
})
const charMap = computed(() => Object.fromEntries(props.characters.map(c => [c.id, c])))
const title = item => item.label && item.label !== item.title ? `${item.label} · ${item.title}` : item.title
const passageUrl = () => `${base}/${chapter.value.number}/passages/${passage.value.index}`
const draftUrl = () => `${passageUrl()}/draft`
const generationUrl = () => `${passageUrl()}/generation`
const shotDur = shot => Number(shot?.duration) || shotSeconds.value || 5
const totalDraftSeconds = computed(() => (draft.value?.shots || []).reduce((acc, s) => acc + shotDur(s), 0))
const fmtClock = sec => `${Math.floor(sec / 60)}:${String(sec % 60).padStart(2, '0')}`
const shotStart = idx => (draft.value?.shots || []).slice(0, idx).reduce((acc, s) => acc + shotDur(s), 0)
const voiceTypeLabel = t => t === 'inner' ? '主角内心 OS' : t === 'dialogue' ? '人物对白' : '场景旁白'

// Split passage text into normal + highlighted segments when hovering/selecting a shot card
const proseParts = computed(() => {
  const text = passage.value?.text || ''
  const quote = focusedShot.value?.source?.trim()
  if (!quote) return [{ text, hl: false }]
  const idx = text.indexOf(quote)
  if (idx !== -1) {
    return [
      { text: text.slice(0, idx), hl: false },
      { text: text.slice(idx, idx + quote.length), hl: true },
      { text: text.slice(idx + quote.length), hl: false },
    ].filter(part => part.text)
  }
  return [{ text, hl: false }]
})

async function request(url, data) {
  const response = await fetch(url, data ? {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(data),
  } : undefined)
  const result = await response.json()
  if (!response.ok) throw new Error(result.error || '请求失败，请重试。')
  return result
}

async function fetchTasks() {
  try {
    const res = await request(tasksUrl)
    tasks.value = res.tasks || []
  } catch {
    // keep existing list
  }
}

async function load(retry = false) {
  loading.value = true
  problem.value = ''
  importFailed.value = false
  try {
    const state = await request(base, retry ? {} : null)
    contents.value = state.chapters
    agentAvailable.value = state.agentAvailable
    storyModel.value = state.storyModel || ''
    shotSeconds.value = state.shotSeconds || 5
    if (Array.isArray(state.voices) && state.voices.length) voices.value = state.voices
    if (state.defaultVoice) narratorVoice.value = state.defaultVoice
    if (state.defaultInnerVoice) innerVoice.value = state.defaultInnerVoice
    message.value = state.message || ''
    importFailed.value = state.status === 'error'
    await fetchTasks()
    if (contents.value.length) await openChapter(contents.value[0])
  } catch (error) {
    problem.value = error.message
    importFailed.value = true
  } finally {
    loading.value = false
  }
}

async function openChapter(item) {
  if (busy.value) return
  const id = ++chapterRequest
  ++draftRequest
  chapter.value = passage.value = draft.value = generation.value = focusedShot.value = null
  problem.value = ''
  try {
    const result = await request(`${base}/${item.number}`)
    if (id !== chapterRequest) return
    chapter.value = result
    automation.value = await request(`${base}/${item.number}/automate`).catch(() => null)
    if (id !== chapterRequest) return
    if (result.passages.length) await openPassage(result.passages[0])
  } catch (error) {
    if (id === chapterRequest) problem.value = error.message
  }
}

async function openPassage(item) {
  if (busy.value) return
  const id = ++draftRequest
  passage.value = item
  draft.value = generation.value = focusedShot.value = null
  dirty.value = false
  problem.value = ''
  const progress = pollGeneration(id)
  if (!item.draftStatus) {
    await progress
    return
  }
  try {
    const result = await request(draftUrl())
    if (id === draftRequest) draft.value = result
  } catch (error) {
    if (id === draftRequest) problem.value = error.message
  }
  await progress
}

async function run(action) {
  if (busy.value || generating.value || !passage.value) return
  processing.value = true
  problem.value = ''
  try {
    draft.value = await request(draftUrl(), { action, shots: action === 'review' ? draft.value.shots : undefined })
    passage.value.draftStatus = draft.value.reviewed ? 'reviewed' : 'draft'
    dirty.value = false
  } catch (error) {
    problem.value = error.message
  } finally {
    processing.value = false
    await fetchTasks()
  }
}

async function recordCompleted(videoUrl, reworkable = true) {
  passage.value.videoUrl = videoUrl
  if (reworkable) passage.value.reworkClipId = `p${chapter.value.number}-${passage.value.index}`
  chapter.value.completedCount = chapter.value.passages.filter(item => item.videoUrl).length
  const row = contents.value.find(item => item.number === chapter.value.number)
  if (row) row.completedCount = chapter.value.completedCount
  const refreshed = await request(`${base}/${chapter.value.number}`).catch(() => null)
  if (refreshed && chapter.value?.number === refreshed.number) {
    chapter.value.chapterVideoUrl = refreshed.chapterVideoUrl
  }
}

async function removeVideo() {
  if (!passage.value || busy.value || generating.value) return
  if (!window.confirm(`确定删除第 ${chapter.value.number} 章 · 片段 ${passage.value.index} 的已生成成片并重新制作吗？`)) return
  processing.value = true
  problem.value = ''
  try {
    const response = await fetch(`${passageUrl()}/video`, { method: 'DELETE' })
    const res = await response.json()
    if (!response.ok) throw new Error(res.error || '删除失败。')
    passage.value.videoUrl = null
    passage.value.reworkClipId = null
    chapter.value.chapterVideoUrl = null
    chapter.value.completedCount = chapter.value.passages.filter(item => item.videoUrl).length
    const row = contents.value.find(item => item.number === chapter.value.number)
    if (row) row.completedCount = chapter.value.completedCount
    generation.value = { status: 'idle', canGenerate: generation.value?.canGenerate }
  } catch (error) {
    problem.value = error.message
  } finally {
    processing.value = false
  }
}

async function pollGeneration(id = draftRequest) {
  if (!passage.value) return
  try {
    const result = await request(generationUrl())
    if (id !== draftRequest) return
    generation.value = result
    if (result.videoUrl) recordCompleted(result.videoUrl)
  } catch (error) {
    if (id === draftRequest) problem.value = error.message
  }
}

async function startVideo() {
  if (busy.value || generating.value || passage.value?.videoUrl || !draft.value?.reviewed || dirty.value) return
  processing.value = true
  problem.value = ''
  try {
    const action = generation.value?.status === 'failed' ? 'retry' : 'start'
    generation.value = await request(generationUrl(), {
      action, voice: narratorVoice.value, innerVoice: innerVoice.value,
    })
    if (generation.value.videoUrl) recordCompleted(generation.value.videoUrl)
  } catch (error) {
    problem.value = error.message
  } finally {
    processing.value = false
  }
}

async function attachVideo(event) {
  const file = event.target.files[0]
  event.target.value = ''
  if (!file || busy.value || generating.value || !passage.value || passage.value.videoUrl) return
  problem.value = ''
  if (!file.name.toLowerCase().endsWith('.mp4') || file.size <= 0 || file.size > 256 * 1024 * 1024) {
    problem.value = '请选择 256 MB 以内的非空 MP4 成片。'
    return
  }
  uploading.value = true
  try {
    const response = await fetch(`${passageUrl()}/video`, {
      method: 'POST', headers: { 'Content-Type': 'application/octet-stream' }, body: file,
    })
    const result = await response.json()
    if (!response.ok) throw new Error(result.error || '关联成片失败，请重试。')
    recordCompleted(result.videoUrl, false)
  } catch (error) {
    problem.value = error.message
  } finally {
    uploading.value = false
  }
}

async function startAutomation() {
  if (!chapter.value || busy.value || automating.value || generating.value) return
  problem.value = ''
  try {
    automation.value = await request(`${base}/${chapter.value.number}/automate`, {
      voice: narratorVoice.value, innerVoice: innerVoice.value,
    })
  } catch (error) {
    problem.value = error.message
  }
}

async function pollAutomation() {
  if (!chapter.value) return
  try {
    const res = await request(`${base}/${chapter.value.number}/automate`)
    automation.value = res
    if (res.status !== 'running') {
      const refreshed = await request(`${base}/${chapter.value.number}`)
      if (refreshed && chapter.value?.number === refreshed.number) {
        chapter.value = refreshed
        const row = contents.value.find(item => item.number === refreshed.number)
        if (row) row.completedCount = refreshed.completedCount
        if (passage.value) {
          const cur = refreshed.passages.find(p => p.index === passage.value.index)
          if (cur) passage.value = cur
        }
      }
      if (res.status === 'failed' && res.error) problem.value = res.error
    }
  } catch {
    // transient polling hiccup
  }
}

async function mergeChapterVideo() {
  if (!chapter.value || busy.value || mergingChapter.value || generating.value) return
  mergingChapter.value = true
  problem.value = ''
  try {
    const res = await request(`${base}/${chapter.value.number}/video`, {})
    chapter.value.chapterVideoUrl = res.chapterVideoUrl
  } catch (error) {
    problem.value = error.message
  } finally {
    mergingChapter.value = false
  }
}

const fmtTime = iso => iso ? new Date(iso).toLocaleTimeString('zh-CN', { hour12: false }) : ''

onMounted(() => {
  load()
  generationTimer = window.setInterval(() => {
    if (generating.value) pollGeneration()
    if (automating.value) pollAutomation()
  }, 2200)
})
onUnmounted(() => clearInterval(generationTimer))
</script>

<template>
  <section aria-label="分镜导演台">
    <section v-if="showTasks" class="diag-drawer" aria-label="任务诊断日志">
      <div class="diag-head">
        <h3><Activity :size="16" style="color: var(--accent);" /> 分镜生成任务日志与错误诊断（最近 {{ tasks.length }} 条）</h3>
        <div style="display: flex; gap: 8px;">
          <button type="button" class="btn btn-outline btn-sm" @click="fetchTasks"><RotateCcw :size="13" /> 刷新</button>
          <button type="button" class="icon-btn" aria-label="关闭日志" @click="emit('close-tasks')"><X :size="15" /></button>
        </div>
      </div>
      <p v-if="!tasks.length" style="font-size: 12px; color: var(--muted);">暂无分镜生成任务记录。</p>
      <div v-else class="diag-list">
        <div v-for="t in tasks" :key="t.id" class="diag-row">
          <div class="diag-row-top">
            <span class="pill" :class="t.status === 'success' ? 'pill-green' : t.status === 'error' ? 'pill-danger' : 'pill-blue'">
              {{ t.status === 'success' ? '成功' : t.status === 'error' ? '失败' : '运行中' }}
            </span>
            <strong>第 {{ t.chapter }} 章 · 片段 {{ t.passage }}</strong>
            <span style="color: var(--muted);">模型：{{ t.model }}</span>
            <span v-if="t.shotCount" style="color: var(--muted);">{{ t.shotCount }} 镜</span>
            <span v-if="t.durationMs" style="color: var(--muted);">{{ (t.durationMs / 1000).toFixed(2) }}s</span>
            <span style="margin-left: auto; color: var(--muted-2);">{{ fmtTime(t.created) }}</span>
          </div>
          <p v-if="t.errorMessage" style="color: var(--danger);">{{ t.errorMessage }}</p>
          <div v-if="t.errorDetail?.quote" class="diag-quote">
            <div>诊断原因：{{ t.errorDetail.detail }}</div>
            <div style="margin-top: 3px;">模型实际输出引文：{{ t.errorDetail.quote }}</div>
          </div>
        </div>
      </div>
    </section>

    <div v-if="loading" class="panel" style="padding: 28px; display: flex; align-items: center; gap: 10px; color: var(--muted);" role="status">
      <LoaderCircle :size="18" class="spin" /> 正在读取章节正文…
    </div>

    <div v-else-if="!contents.length" class="panel" style="padding: 28px; display: flex; align-items: center; gap: 12px; color: var(--muted);" role="status">
      <span>{{ problem || message || '暂无拆章正文。' }}</span>
      <button v-if="importFailed" class="btn btn-ghost btn-sm" type="button" @click="load(true)">重新解析</button>
    </div>

    <div v-else class="director-grid">
      <aside class="chapter-rail" aria-label="章节目录">
        <div class="chapter-rail-head">
          <span>章节目录</span>
          <span class="pill pill-blue">{{ contents.length }} 章</span>
        </div>
        <input v-model="filter" type="search" placeholder="搜索章节标题或序号…" />
        <ul class="chapter-list-items">
          <li v-for="item in listed" :key="item.number">
            <button
              class="chapter-item"
              :class="{ active: chapter?.number === item.number }"
              type="button"
              :disabled="busy"
              @click="openChapter(item)"
            >
              <span class="chapter-item-name">{{ title(item) }}</span>
              <span class="chapter-item-count" :class="{ done: item.passageCount > 0 && item.completedCount === item.passageCount }">
                <Check v-if="item.passageCount > 0 && item.completedCount === item.passageCount" :size="12" />
                {{ item.completedCount }}/{{ item.passageCount }}
              </span>
            </button>
          </li>
        </ul>
        <p v-if="!listed.length" style="padding: 10px 4px; font-size: 12px; color: #64748b;">找不到匹配的章节。</p>
      </aside>

      <section class="panel prose-col" aria-label="正文与片源控制">
        <template v-if="chapter">
          <div class="reader-head">
            <div>
              <h2>{{ title(chapter) }}</h2>
              <p class="reader-sub">{{ chapter.charCount.toLocaleString() }} 字 · {{ chapter.passages.length }} 个语义片段 · 成片 {{ chapter.completedCount }}/{{ chapter.passages.length }}</p>
            </div>
          </div>

          <div class="passage-pills" aria-label="正文片段">
            <button
              v-for="item in chapter.passages"
              :key="item.index"
              type="button"
              class="passage-pill"
              :class="{ active: item.index === passage?.index }"
              :disabled="busy"
              @click="openPassage(item)"
            >
              <span>片段 {{ item.index }}</span>
              <Check v-if="item.videoUrl" :size="13" style="color: #10b981;" />
              <span v-else-if="item.draftStatus === 'reviewed'" class="dot dot-reviewed" title="分镜已审"></span>
              <span v-else-if="item.draftStatus === 'draft'" class="dot" title="草稿待审"></span>
            </button>
          </div>

          <div v-if="passage" class="prose-box">
            <template v-for="(part, i) in proseParts" :key="i">
              <mark v-if="part.hl" class="prose-hl">{{ part.text }}</mark>
              <template v-else>{{ part.text }}</template>
            </template>
          </div>

          <details class="prose-full">
            <summary>展开整章原文</summary>
            <div class="prose-box">{{ chapter.body }}</div>
          </details>

          <div v-if="passage" class="action-toolbar" style="flex-wrap: wrap;">
            <label style="display: inline-flex; align-items: center; gap: 6px; font-size: 12px; color: var(--muted);">
              <span>主角内心OS</span>
              <select v-model="innerVoice" class="shot-mini-select" :disabled="busy || generating || automating">
                <option v-for="v in voices" :key="v.id" :value="v.id">{{ v.label }}</option>
              </select>
            </label>
            <label style="display: inline-flex; align-items: center; gap: 6px; font-size: 12px; color: var(--muted);">
              <span>旁白音色</span>
              <select v-model="narratorVoice" class="shot-mini-select" :disabled="busy || generating || automating">
                <option v-for="v in voices" :key="v.id" :value="v.id">{{ v.label }}</option>
              </select>
            </label>
          </div>

          <div v-if="passage" class="action-toolbar">
            <template v-if="passage.videoUrl">
              <a class="btn btn-primary btn-sm" :href="passage.videoUrl" target="_blank" rel="noopener">
                <Film :size="14" /> 查看片段成片
              </a>
              <a v-if="passage.reworkClipId" class="btn btn-soft-blue btn-sm" :href="`/novels/${novelId}/clips/${passage.reworkClipId}`">
                <ScanLine :size="14" /> 单镜返工工作台
              </a>
              <button type="button" class="btn btn-danger btn-sm" :disabled="busy || generating" @click="removeVideo">
                <Trash2 :size="14" /> 删除重做
              </button>
            </template>
            <template v-else>
              <input ref="videoInput" type="file" accept=".mp4,video/mp4" hidden @change="attachVideo" />
              <button type="button" class="btn btn-ghost btn-sm" :disabled="busy || generating" @click="videoInput?.click()">
                <Plus :size="14" /> {{ uploading ? '关联中…' : '关联 MP4 成片' }}
              </button>
              <button v-if="draft?.reviewed && generation?.canGenerate" type="button" class="btn btn-primary btn-sm" :disabled="busy || generating || dirty" @click="startVideo">
                <LoaderCircle v-if="generating" :size="14" class="spin" />
                <RotateCcw v-else-if="generation.status === 'failed'" :size="14" />
                <Sparkles v-else :size="14" />
                {{ generation.status === 'failed' ? '继续生成视频' : generating ? '正在合成视频…' : '生成片段视频' }}
              </button>
            </template>
          </div>

          <p v-if="generating || generation?.status === 'failed'" class="gen-note" role="status">
            {{ generation.message }}（{{ generation.completed }}/{{ generation.total }} 镜头）
          </p>

          <div v-if="chapter.passageCount > 0 && chapter.completedCount < chapter.passageCount" class="action-toolbar">
            <button
              v-if="generation?.canGenerate"
              type="button"
              class="btn btn-primary btn-sm"
              :disabled="busy || generating || automating"
              @click="startAutomation"
            >
              <LoaderCircle v-if="automating" :size="14" class="spin" />
              <Sparkles v-else :size="14" />
              {{ automating ? '全自动流水线运行中…' : `一键全自动生成并合片（共 ${chapter.passageCount} 段）` }}
            </button>
          </div>

          <p v-if="automating || automation?.status === 'failed'" class="gen-note" role="status">
            {{ automation.message }}（已完成 {{ automation.completedPassages ?? 0 }}/{{ automation.totalPassages ?? chapter.passageCount }} 段）
          </p>

          <div v-if="chapter.passageCount > 0 && chapter.completedCount === chapter.passageCount" class="action-toolbar">
            <a v-if="chapter.chapterVideoUrl" class="btn btn-primary btn-sm" :href="chapter.chapterVideoUrl" target="_blank" rel="noopener">
              <Film :size="14" /> 查看整章完整大视频
            </a>
            <button type="button" class="btn btn-ghost btn-sm" :disabled="busy || mergingChapter || generating" @click="mergeChapterVideo">
              <LoaderCircle v-if="mergingChapter" :size="14" class="spin" />
              <Sparkles v-else :size="14" />
              {{ mergingChapter ? '正在重新合成…' : chapter.chapterVideoUrl ? '手动重合成整章' : `立即合成整章视频（${chapter.passageCount} 片段）` }}
            </button>
          </div>
        </template>
      </section>

      <section class="panel board-col" aria-label="分镜时间线导演板">
        <div v-if="problem" class="alert alert-error" role="alert" style="margin-bottom: 14px;">
          <CircleAlert :size="16" style="flex-shrink: 0; margin-top: 2px;" />
          <div style="flex: 1;">
            <div>{{ problem }}</div>
            <button type="button" class="btn-text" style="padding-left: 0; margin-top: 4px; color: #991b1b;" @click="emit('open-tasks')">
              查看任务诊断明细 →
            </button>
          </div>
          <button type="button" class="alert-close" aria-label="关闭" @click="problem = ''"><X :size="15" /></button>
        </div>

        <template v-if="passage && !draft">
          <div class="prompt-empty-card">
            <h3><Sparkles :size="18" style="color: var(--accent);" /> 为片段 {{ passage.index }} 生成镜头提示词</h3>
            <p>
              {{ agentAvailable
                ? `将结合左侧上下文与角色设定卡，调用 ${storyModel || '本地大模型'} 动态生成 2–6 个约 ${shotSeconds} 秒的中文导演级镜头提示词、台词与说话语气。`
                : '当前未配置大模型，将按文本段落规则切分生成基础分镜草稿。' }}
            </p>
            <button class="btn btn-primary" type="button" :disabled="busy" @click="run('generate')">
              <LoaderCircle v-if="processing" :size="16" class="spin" />
              <Sparkles v-else :size="16" />
              {{ processing ? '正在生成分镜提示词…' : agentAvailable ? `用 ${storyModel || '模型'} 生成镜头提示词` : '生成分镜草稿' }}
            </button>
          </div>
        </template>

        <form v-else-if="draft?.shots.length" @submit.prevent="run('review')">
          <header class="board-head">
            <div>
              <h3>
                片段 {{ passage.index }} · 分镜导演板
                <span class="pill" :class="draft.reviewed && !dirty ? 'pill-accent' : 'pill-amber'">
                  {{ draft.reviewed && !dirty ? '已审核' : '待审核' }}
                </span>
              </h3>
              <p>悬停任意镜头卡可在左侧正文高亮对应原文 · 共 {{ draft.shots.length }} 镜（约 {{ totalDraftSeconds }} 秒，合成时自动裁减尾寂留白）</p>
            </div>
            <div class="board-actions">
              <button
                v-if="agentAvailable"
                class="btn btn-ghost btn-sm"
                type="button"
                :disabled="busy || dirty || generating || !!passage?.videoUrl || generation?.status === 'failed'"
                @click="run('regenerate')"
              >
                <LoaderCircle v-if="processing" :size="14" class="spin" />
                <Sparkles v-else :size="14" />
                {{ draft.origin === 'agent' ? '重新生成' : '用模型重写' }}
              </button>
              <button class="btn btn-primary btn-sm" type="submit" :disabled="busy || generating || (draft.reviewed && !dirty)">
                <Check :size="14" /> {{ processing ? '保存中…' : '保存审核' }}
              </button>
            </div>
          </header>

          <div class="shot-cards">
            <section
              v-for="(shot, shotIdx) in draft.shots"
              :key="shot.index"
              class="shot-card"
              :class="{ focused: focusedShot?.index === shot.index }"
              @mouseenter="focusedShot = shot"
              @focusin="focusedShot = shot"
            >
              <div class="shot-card-top">
                <div class="shot-card-title">
                  <span class="shot-num">SHOT {{ String(shot.index).padStart(2, '0') }}</span>
                  <span style="font-size: 12px; color: var(--muted); font-weight: 500;">{{ fmtClock(shotStart(shotIdx)) }} – {{ fmtClock(shotStart(shotIdx) + shotDur(shot)) }}</span>
                  <span class="pill" :class="shot.voiceType === 'inner' ? 'pill-amber' : shot.dialogue ? 'pill-blue' : ''" style="font-size: 11px;">
                    {{ voiceTypeLabel(shot.dialogue ? 'dialogue' : (shot.voiceType || 'narration')) }}
                  </span>
                  <span v-if="shot.sceneId" class="pill pill-green mono" style="font-size: 10.5px;" title="v5 固定场景双图锁定 ID">
                    scene:{{ shot.sceneId }}
                  </span>
                </div>
                <div class="shot-controls-row">
                  <img
                    v-if="shot.characterId && charMap[shot.characterId]?.imageUrl && shot.transition === 'cut'"
                    :src="charMap[shot.characterId].imageUrl"
                    :alt="charMap[shot.characterId].name"
                    class="char-mini-avatar"
                  />
                  <select v-model="shot.voiceType" class="shot-mini-select" aria-label="声道类型" :disabled="busy || generating || !!shot.dialogue" @change="dirty = true">
                    <option value="dialogue">人物对白</option>
                    <option value="inner">主角内心 OS</option>
                    <option value="narration">场景旁白</option>
                  </select>
                  <select v-model.number="shot.duration" class="shot-mini-select" aria-label="单镜时长" :disabled="busy || generating" @change="dirty = true">
                    <option v-for="sec in [4, 5, 6, 7, 8]" :key="sec" :value="sec">{{ sec }} 秒</option>
                  </select>
                  <select v-model="shot.characterId" class="shot-mini-select" aria-label="角色参考" :disabled="busy || generating" @change="dirty = true">
                    <option value="">无固定角色</option>
                    <option v-for="c in characters" :key="c.id" :value="c.id">
                      {{ c.name }}{{ c.imageUrl ? '（有图）' : '' }}
                    </option>
                  </select>
                  <select v-model="shot.transition" class="shot-mini-select" aria-label="接镜方式" :disabled="busy || generating" @change="dirty = true">
                    <option value="cut">独立起镜</option>
                    <option value="continue">{{ shot.index === 1 ? '↳ 沿用上段尾帧' : '↳ 沿用上镜尾帧' }}</option>
                  </select>
                </div>
              </div>

              <div class="shot-source-chip">
                <b>原文依据</b>{{ shot.source }}
              </div>

              <div class="shot-fields">
                <label class="shot-field-label">
                  <span>统一场景锚点（同场戏保持一致）</span>
                  <input v-model="shot.scene" class="field-input" maxlength="200" type="text" placeholder="如：美式深胡桃木闭门会议室，冷白顶光、长条木桌，无记者相机" :disabled="busy || generating" @input="dirty = true" />
                </label>
                <label class="shot-field-label">
                  <span style="display: flex; justify-content: space-between;">
                    <span>画面提示词</span>
                    <span>{{ shot.prompt.length }} 字</span>
                  </span>
                  <textarea v-model="shot.prompt" class="field-textarea" rows="3" required maxlength="2000" :disabled="busy || generating" @input="dirty = true" />
                </label>
                <div class="shot-dlg-row">
                  <label class="shot-field-label">
                    <span>人物台词（无则留空）</span>
                    <input v-model="shot.dialogue" class="field-input" maxlength="100" type="text" placeholder="角色开口台词（≤25字）" :disabled="busy || generating" @input="dirty = true" />
                  </label>
                  <label class="shot-field-label">
                    <span>说话 / 旁白语气</span>
                    <input v-model="shot.tone" class="field-input" maxlength="80" type="text" placeholder="如：低沉疲惫 / 低沉悬疑叙述" :disabled="busy || generating || (!shot.dialogue && !shot.narration)" @input="dirty = true" />
                  </label>
                </div>
                <label class="shot-field-label">
                  <span>{{ shot.voiceType === 'inner' ? '主角第一人称内心独白 OS（自动配主角混响声 + 淡金斜体字幕）' : '场景旁白解说（无台词时自动配音并压底部字幕）' }}</span>
                  <input v-model="shot.narration" class="field-input" maxlength="120" type="text" :placeholder="shot.voiceType === 'inner' ? '如：噗，每次听他们一本正经喊拯救人类，我都觉得像在演特摄片！' : '如：林枫重生到三体世界，发现父亲竟是面壁者。'" :disabled="busy || generating || !!shot.dialogue" @input="dirty = true" />
                </label>
              </div>
            </section>
          </div>

          <div class="draft-footer">
            <button class="btn btn-primary" type="submit" :disabled="busy || generating || (draft.reviewed && !dirty)">
              <Check :size="16" /> {{ processing ? '保存中…' : '保存并标记已审核' }}
            </button>
          </div>
        </form>
      </section>
    </div>
  </section>
</template>

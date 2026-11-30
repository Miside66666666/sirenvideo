<script setup>
import { computed, nextTick, onMounted, onUnmounted, ref } from 'vue'
import {
  ArrowDownToLine, ArrowLeft, ArrowRight, Check, ChevronDown, ChevronRight,
  CircleAlert, Clapperboard, Film, Focus, Frame, History, LoaderCircle,
  Play, Plus, RotateCcw, ScanLine, Sparkles, Subtitles, VolumeX, X,
} from './icons.js'
import ShotPreview from './components/ShotPreview.vue'

const props = defineProps({ apiPath: { type: String, required: true }, novelUrl: { type: String, required: true } })

const data = ref(null)
const selected = ref(1)
const kind = ref('video')
const quality = ref('fast')
const patchMode = ref('blend')
const patchStart = ref(0)
const patchEnd = ref(2)
const prompt = ref('')
const criticH3Prompt = ref('')
const criticDuration = ref(null)
const audio = ref('keep')
const cues = ref([])
const versionId = ref('')
const autoFollow = ref(true)
const busy = ref(false)
const qaBusy = ref(false)
const notice = ref('')
const error = ref('')
const historyOpen = ref(false)
let timer

const shot = computed(() => data.value?.shots.find(item => item.id === selected.value))
const shotQa = computed(() => {
  const list = data.value?.qaReport?.shots || []
  return list.find(item => Number(item.shotIndex) === Number(selected.value)) || null
})
const passageQaCoords = computed(() => {
  const m = /^p(\d+)-(\d+)$/.exec(data.value?.clip?.id || '')
  return m && data.value?.novel?.id ? { novelId: data.value.novel.id, chapter: m[1], passage: m[2] } : null
})
const qaCheckLabels = {
  face_similarity: '人脸',
  scene_similarity: '场景',
  asr_completeness: '台词/尾音',
  voice_similarity: '声纹',
  motion_dynamics: '光流动态',
}
function fmtQaScore(name, check) {
  if (!check || check.skipped || check.score == null) return '跳过'
  return name === 'motion_dynamics' ? Number(check.score).toFixed(1) : `${Math.round(Number(check.score) * 100)}%`
}
async function runShotQa() {
  if (!passageQaCoords.value || qaBusy.value) return
  qaBusy.value = true
  error.value = ''
  try {
    const { novelId, chapter, passage } = passageQaCoords.value
    await api(`/api/novels/${novelId}/chapters/${chapter}/passages/${passage}/qa/run`, { shotIndex: selected.value })
    await refresh()
    notice.value = `镜头 ${label(selected.value)} 5 维 Critic 质检已完成。`
  } catch (err) {
    error.value = err.message
  } finally {
    qaBusy.value = false
  }
}
function applyCriticPrompt() {
  const attr = shotQa.value?.attribution
  if (attr?.revisedPrompt) {
    prompt.value = attr.revisedPrompt
    criticH3Prompt.value = attr.revisedH3Prompt || ''
    criticDuration.value = attr.suggestedDuration || null
    kind.value = 'video'
    notice.value = `已套用 ${attr.engine || 'Critic'} 归因改写（含双图锁定 H3 Prompt${criticDuration.value ? ` · 建议 ${criticDuration.value}秒` : ''}），可直接点击「生成候选视频」。`
  }
}
async function approveHitlPassage() {
  if (!passageQaCoords.value || qaBusy.value) return
  qaBusy.value = true
  error.value = ''
  try {
    const { novelId, chapter, passage } = passageQaCoords.value
    await api(`/api/novels/${novelId}/chapters/${chapter}/passages/${passage}/qa/approve`, { note: '单镜返工台人工确认放行' })
    await refresh()
    notice.value = '已人工确认放行（HITL），后续合片流程已解锁。'
  } catch (err) {
    error.value = err.message
  } finally {
    qaBusy.value = false
  }
}
const shotDur = computed(() => shot.value?.duration || data.value?.shotSeconds || 5)
const current = computed(() => shot.value?.versions.find(version => version.id === shot.value.approved))
const newest = computed(() => shot.value?.versions[0])
const candidate = computed(() => autoFollow.value
  ? newest.value
  : shot.value?.versions.find(version => version.id === versionId.value))
const activeJob = computed(() => shot.value?.versions.find(version => ['queued', 'running'].includes(version.status)))
const previewCurrent = computed(() => current.value?.video || shot.value?.original)
const previewCaptions = computed(() => current.value ? (current.value.provider ? [] : current.value.captions) : shot.value?.captions || [])
const label = id => String(id).padStart(2, '0')
const fmtSec = s => `${String(Math.floor(s / 60)).padStart(2, '0')}:${String(s % 60).padStart(2, '0')}`
const totalDur = computed(() => (data.value?.shots || []).reduce((acc, item) => acc + (item.duration || data.value?.shotSeconds || 5), 0))
const clipStart = index => (data.value?.shots || []).slice(0, index).reduce((acc, item) => acc + (item.duration || data.value?.shotSeconds || 5), 0)
const versionsLabel = version => {
  if (version.kind === 'post') return '声音与字幕'
  if (version.kind === 'patch') return version.patchMode === 'fl2v' ? '区间补拍' : '坏帧平滑修复'
  return version.provider ? (version.quality === 'high' ? 'AI 高质重拍' : 'AI 重生成') : '模拟重生成'
}
const statusLabels = { queued: '排队中', running: '处理中', ready: '可以预览', failed: '处理失败' }

async function api(path, body) {
  const response = await fetch(path, body ? {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
  } : undefined)
  const payload = await response.json()
  if (!response.ok) throw new Error(payload.error || '请求失败，请检查后端连接。')
  return payload
}

function loadForm() {
  if (!shot.value) return
  prompt.value = current.value?.prompt || shot.value.visual
  criticH3Prompt.value = ''
  criticDuration.value = null
  audio.value = current.value?.audio || 'keep'
  cues.value = previewCaptions.value.map(cue => ({ start: cue.start, end: cue.end, text: cue.text }))
}

function pickShot(id) {
  if (busy.value || !data.value?.shots.some(item => item.id === id)) return
  selected.value = id
  kind.value = 'video'
  versionId.value = ''
  autoFollow.value = true
  historyOpen.value = false
  error.value = ''
  notice.value = ''
  loadForm()
}

async function refresh() {
  data.value = await api(props.apiPath)
}

async function boot() {
  try {
    await refresh()
    pickShot(data.value.shots.some(item => item.id === selected.value) ? selected.value : data.value.shots[0]?.id)
  } catch (problem) {
    error.value = problem instanceof TypeError ? '连接工作台失败，请确认 Python 后端正在运行。' : problem.message
  }
}

async function mutate(operation, body, message) {
  if (busy.value) return
  error.value = ''
  notice.value = ''
  busy.value = true
  try {
    await api(`${props.apiPath}/shots/${selected.value}/${operation}`, body)
    await refresh()
    notice.value = message
    return true
  } catch (problem) {
    error.value = problem.message
    return false
  } finally {
    busy.value = false
  }
}

async function submit() {
  const idem = window.crypto?.randomUUID ? window.crypto.randomUUID() : `idem-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`
  const payload = {
    kind: kind.value, prompt: prompt.value, audio: audio.value, captions: cues.value,
    quality: quality.value, idempotencyKey: idem,
  }
  if (kind.value === 'video' && criticH3Prompt.value) {
    payload.h3Prompt = criticH3Prompt.value
  }
  if (kind.value === 'video' && criticDuration.value) {
    payload.duration = Number(criticDuration.value)
  }
  if (kind.value === 'patch') {
    payload.patchMode = patchMode.value
    payload.patchStart = Number(patchStart.value)
    payload.patchEnd = Number(patchEnd.value)
  }
  const saved = await mutate('jobs', payload, '已提交单镜头任务。')
  if (saved) {
    autoFollow.value = true
    historyOpen.value = false
  }
}

async function approve(id) {
  const saved = await mutate('approve', { id, expected: shot.value.approved },
    id ? '已采用候选版本，正在刷新本镜 5 维质检…' : '已恢复原始版本。')
  if (saved) {
    loadForm()
    if (passageQaCoords.value) await runShotQa()
  }
}

async function retry(version) {
  if (await mutate('retry', { id: version.id }, '继续原任务。')) {
    versionId.value = version.id
    autoFollow.value = false
  }
}

function chooseVersion(version) {
  autoFollow.value = false
  versionId.value = version.id
  historyOpen.value = false
}

async function addCue() {
  if (cues.value.length >= 12) return
  const lim = shotDur.value
  const start = Math.max(0, ...cues.value.map(cue => Number(cue.end) || 0))
  cues.value.push({ start: start < lim ? start : 0, end: start < lim ? Math.min(lim, start + 1) : 1, text: '' })
  await nextTick()
  document.querySelector('.nle-cue:last-child textarea')?.focus()
}

async function poll() {
  if (busy.value || !data.value?.shots.some(item => item.versions.some(version => ['queued', 'running'].includes(version.status)))) return
  const connectionError = '连接暂时中断，恢复后会继续更新任务状态。'
  try {
    const update = await api(props.apiPath)
    if (!busy.value) {
      data.value = update
      if (error.value === connectionError) error.value = ''
    }
  } catch {
    if (!busy.value) error.value = connectionError
  }
}

function switchClip(event) {
  const nextId = event.target.value
  if (!nextId || !data.value?.novel?.id || nextId === data.value?.clip?.id) return
  window.location.assign(`/novels/${data.value.novel.id}/clips/${nextId}`)
}

onMounted(() => {
  boot()
  timer = window.setInterval(poll, 1400)
})
onUnmounted(() => clearInterval(timer))
</script>

<template>
  <div class="nle-shell">
    <header class="nle-topbar">
      <div class="nle-topbar-left">
        <a href="/" class="cloud-brand" aria-label="镜序云台首页">
          <span class="cloud-brand-mark"><ScanLine :size="17" :stroke-width="2.3" /></span>
          <span>镜序云</span>
        </a>
        <nav class="crumb" aria-label="当前位置">
          <a href="/">项目实例</a>
          <ChevronRight :size="14" />
          <a :href="novelUrl">{{ data?.novel.title || '小说详情' }}</a>
          <ChevronRight :size="14" />
          <select
            v-if="data?.availableClips?.length"
            class="shot-mini-select"
            style="min-width: 148px; font-weight: 600;"
            :value="data.clip?.id"
            aria-label="切换返工片段"
            @change="switchClip"
          >
            <option v-if="!data.availableClips.some(c => c.id === data.clip?.id)" :value="data.clip?.id">
              {{ data.clip?.title || '早期示例片段' }}
            </option>
            <option v-for="c in data.availableClips" :key="c.id" :value="c.id">
              {{ c.title }}（{{ c.shotCount }}镜）
            </option>
          </select>
          <span v-else>{{ data?.clip.title || '单镜返工影棚' }}</span>
        </nav>
      </div>

      <div v-if="shot" class="nle-topbar-center">
        <button type="button" class="icon-btn" aria-label="上一镜" :disabled="shot.id <= 1 || busy" @click="pickShot(shot.id - 1)">
          <ArrowLeft :size="15" />
        </button>
        <span class="pill pill-blue">镜头 {{ label(shot.id) }} / {{ label(data.shots.length) }} · {{ shot.title }}</span>
        <button type="button" class="icon-btn" aria-label="下一镜" :disabled="shot.id >= data.shots.length || busy" @click="pickShot(shot.id + 1)">
          <ArrowRight :size="15" />
        </button>
      </div>

      <div class="nle-topbar-right">
        <span class="pill" :class="data?.mode === 'comfy' ? 'pill-green' : 'pill-amber'">
          {{ data?.mode === 'comfy' ? 'ComfyUI 已连接' : data ? '本地演示模式' : '连接中' }}
        </span>
        <button v-if="shot" class="btn btn-outline btn-sm" type="button" :aria-expanded="historyOpen" @click="historyOpen = !historyOpen">
          <History :size="14" /> 版本记录 <ChevronDown :size="13" />
        </button>
        <a :href="novelUrl" class="btn btn-outline btn-sm">
          <ArrowLeft :size="14" /> 返回工作台
        </a>
      </div>

      <section v-if="historyOpen && shot" class="nle-history-pop" aria-label="版本记录">
        <div style="display: flex; justify-content: space-between; align-items: center; padding-bottom: 8px; border-bottom: 1px solid var(--line); margin-bottom: 8px; font-size: 13px;">
          <strong>镜头 {{ label(shot.id) }} 版本记录</strong>
          <button type="button" class="icon-btn" aria-label="关闭" @click="historyOpen = false"><X :size="14" /></button>
        </div>
        <div class="nle-history-row">
          <div><strong>V01 · 原始镜头</strong><span v-if="!current">当前采用</span></div>
          <button v-if="current" class="btn-text" type="button" :disabled="busy" @click="approve(null)">恢复</button>
        </div>
        <button v-for="version in shot.versions" :key="version.id" type="button" class="nle-history-row" @click="chooseVersion(version)">
          <div>
            <strong>V{{ label(version.number) }} · {{ versionsLabel(version) }}</strong>
            <span>{{ statusLabels[version.status] }}</span>
          </div>
          <Check v-if="version.id === shot.approved" :size="15" style="color: var(--success);" />
          <ChevronRight v-else :size="15" />
        </button>
      </section>
    </header>

    <template v-if="shot">
      <div class="nle-stage">
        <div class="nle-monitors-wrap">
          <div v-if="shot.needsReview" class="alert alert-warn">
            <CircleAlert :size="16" />
            <span>上一镜的尾帧已更新，请复查此镜头的衔接。</span>
          </div>
          <div v-if="error || notice" :class="['alert', error ? 'alert-error' : 'alert-success']" role="status">
            <component :is="error ? CircleAlert : Check" :size="16" />
            <span>{{ error || notice }}</span>
            <button type="button" class="alert-close" aria-label="关闭提示" @click="error = ''; notice = ''"><X :size="15" /></button>
          </div>

          <div class="nle-monitors">
            <section class="nle-monitor">
              <header class="nle-monitor-head">
                <span><span class="status-dot online"></span> 当前正式版</span>
                <span class="pill pill-blue">V{{ label(current?.number || 1) }}</span>
              </header>
              <ShotPreview :key="previewCurrent" :src="previewCurrent" :poster="current ? undefined : shot.poster" :captions="current ? [] : previewCaptions" :duration="current?.duration || shotDur" label="当前正式版" />
              <footer class="nle-monitor-foot">
                <span>{{ current ? versionsLabel(current) : '原始素材' }}</span>
                <span style="color: var(--success); font-weight: 600;">已采用</span>
              </footer>
            </section>

            <section class="nle-monitor">
              <header class="nle-monitor-head">
                <span><span class="status-dot warn"></span> 候选对比版</span>
                <span class="pill">{{ candidate ? 'V' + label(candidate.number) : '—' }}</span>
              </header>
              <ShotPreview v-if="candidate?.status === 'ready'" :key="candidate.id" :src="candidate.video" :duration="candidate.duration || shotDur" label="候选对比版" />
              <div v-else class="nle-candidate-empty">
                <div class="nle-candidate-inner">
                  <LoaderCircle v-if="activeJob && candidate?.id === activeJob.id" :size="24" class="spin" style="color: var(--accent);" />
                  <CircleAlert v-else-if="candidate?.status === 'failed'" :size="24" style="color: var(--danger);" />
                  <Clapperboard v-else :size="24" style="color: var(--muted-2);" />
                  <strong>{{ candidate ? statusLabels[candidate.status] : '等待候选版本' }}</strong>
                  <p>{{ candidate?.message || '在右侧检查器修改提示词或字幕后提交生成。' }}</p>
                  <progress v-if="candidate && ['queued', 'running'].includes(candidate.status)" :value="candidate.progress" max="100"></progress>
                  <button v-if="candidate?.status === 'failed'" type="button" class="btn btn-outline btn-sm" :disabled="busy || !!activeJob" @click="retry(candidate)">
                    <RotateCcw :size="13" /> 继续原任务
                  </button>
                </div>
              </div>
              <footer class="nle-monitor-foot">
                <span>
                  {{ candidate ? versionsLabel(candidate) : '生成后在此对比' }}
                  <span v-if="candidate?.reused" class="pill pill-green" style="margin-left: 6px; padding: 1px 6px; font-size: 11px;">算力缓存复用</span>
                </span>
                <a v-if="candidate?.status === 'ready'" class="btn-text" :href="candidate.video" :download="`shot-${label(shot.id)}-v${label(candidate.number)}.mp4`">
                  <ArrowDownToLine :size="14" /> 下载 MP4
                </a>
              </footer>
            </section>
          </div>

          <div class="nle-action-bar">
            <div class="nle-action-bar-info">
              <span><Frame :size="14" style="vertical-align: -2px;" /> 首帧：{{ shot.anchorLabel }}</span>
              <span>·</span>
              <span><Film :size="14" style="vertical-align: -2px;" /> {{ shotDur.toFixed(2) }} 秒</span>
              <span v-if="candidate?.status === 'ready' && candidate.provider && candidate.captions.length" style="color: var(--amber);">
                · 新配音需重新校对字幕时间
              </span>
            </div>
            <button class="btn btn-primary btn-sm" type="button" :disabled="candidate?.status !== 'ready' || candidate.id === shot.approved || busy" @click="approve(candidate.id)">
              <Check :size="15" /> {{ candidate && candidate.id === shot.approved ? '已采用候选' : '采用候选替换正式版' }}
            </button>
          </div>

          <!-- 5-Dimension Critic QA Telemetry Strip -->
          <div v-if="passageQaCoords" class="nle-action-bar" style="flex-direction: column; align-items: stretch; gap: 10px;">
            <div style="display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center; gap: 8px;">
              <div style="display: flex; align-items: center; gap: 8px; flex-wrap: wrap;">
                <strong style="font-size: 13px; color: var(--ink-strong);">多模态 Critic 5 维体检</strong>
                <span v-if="shotQa" class="pill" :class="shotQa.passed ? 'pill-green' : shotQa.humanApproved ? 'pill-blue' : 'pill-danger'">
                  {{ shotQa.passed ? `质检合格 · ${shotQa.overallScore}分` : shotQa.humanApproved ? '人工已放行' : `质检预警 · ${shotQa.overallScore}分` }}
                </span>
                <span v-else class="pill">尚未体检</span>
              </div>
              <div style="display: flex; flex-wrap: wrap; gap: 6px;">
                <button v-if="shotQa && !shotQa.passed && shotQa.attribution?.revisedPrompt" type="button" class="btn btn-soft-blue btn-sm" @click="applyCriticPrompt">
                  <Sparkles :size="13" /> 套用归因改写 Prompt
                </button>
                <button v-if="data?.qaReport?.needsHumanReview" type="button" class="btn btn-soft-green btn-sm" :disabled="qaBusy" @click="approveHitlPassage">
                  <Check :size="13" /> 人工放行继续合片 (HITL)
                </button>
                <button type="button" class="btn btn-outline btn-sm" :disabled="qaBusy" @click="runShotQa">
                  <LoaderCircle v-if="qaBusy" :size="13" class="spin" />
                  <RotateCcw v-else :size="13" />
                  {{ qaBusy ? '体检中…' : '运行本镜 5 维质检' }}
                </button>
              </div>
            </div>

            <div v-if="shotQa" class="qa-metrics-row">
              <div
                v-for="(labelText, key) in qaCheckLabels"
                :key="key"
                class="qa-metric-chip"
                :class="{ fail: shotQa.checks?.[key] && !shotQa.checks[key].passed, skip: shotQa.checks?.[key]?.skipped }"
                :title="shotQa.checks?.[key]?.detail || ''"
              >
                <span>{{ labelText }}</span>
                <strong class="tabular">{{ fmtQaScore(key, shotQa.checks?.[key]) }}</strong>
              </div>
            </div>

            <div v-if="shotQa && !shotQa.passed && shotQa.attribution?.rootCause" class="qa-attr-box">
              <strong style="color: #b91c1c;">归因诊断（{{ shotQa.attribution.engine }}）：</strong>
              <span>{{ shotQa.attribution.rootCause }}</span>
            </div>
          </div>
        </div>

        <aside class="nle-inspector">
          <div class="nle-inspector-head">
            <div>
              <h2>镜头检查器</h2>
              <p>镜头 {{ label(shot.id) }} · {{ shot.title }}</p>
            </div>
            <Focus :size="18" style="color: var(--muted);" />
          </div>

          <div class="nle-mode-switch" aria-label="返工方式">
            <button type="button" class="nle-mode-btn" :class="{ selected: kind === 'video' }" @click="kind = 'video'">
              <strong><Sparkles :size="13" /> 重生视频</strong>
              <small>整镜重构画面</small>
            </button>
            <button type="button" class="nle-mode-btn" :class="{ selected: kind === 'patch' }" @click="kind = 'patch'">
              <strong><Frame :size="13" /> 局部补拍</strong>
              <small>修坏帧/桥接重拍</small>
            </button>
            <button type="button" class="nle-mode-btn" :class="{ selected: kind === 'post' }" @click="kind = 'post'">
              <strong><Subtitles :size="13" /> 声音与字幕</strong>
              <small>复用当前画面</small>
            </button>
          </div>

          <form style="display: grid; gap: 13px;" @submit.prevent="submit">
            <template v-if="kind === 'video'">
              <div>
                <div class="nle-label"><span>画面提示词</span><span>{{ prompt.length }} / 3500</span></div>
                <textarea v-model="prompt" class="nle-textarea" maxlength="3500" rows="5" required />
              </div>
              <div>
                <div class="nle-label"><span>推理采样质量</span></div>
                <select v-model="quality" class="nle-select">
                  <option value="fast">极速模式（8 步 Lightning · 省算力）</option>
                  <option value="high">高画质模式（20 步全采样 · 动作更丰富）</option>
                </select>
              </div>
              <div v-if="shot.dialogue" class="nle-quote">
                <span>原定台词</span>
                <p>「{{ shot.dialogue }}」</p>
              </div>
            </template>

            <template v-else-if="kind === 'patch'">
              <div>
                <div class="nle-label"><span>局部修补策略</span></div>
                <select v-model="patchMode" class="nle-select">
                  <option value="blend">坏帧本地平滑擦除（0 算力 · 适合 1 秒内闪崩/重影）</option>
                  <option value="fl2v">首尾帧区间桥接补拍（FL2V · 只重拍出错那几秒）</option>
                </select>
              </div>
              <div class="nle-cue-times" style="grid-template-columns: 1fr 1fr;">
                <label><span>故障起始 (秒)</span><input v-model.number="patchStart" class="nle-input" type="number" min="0" :max="shotDur - 0.1" step=".05" required /></label>
                <label><span>故障结束 (秒)</span><input v-model.number="patchEnd" class="nle-input" type="number" min="0.1" :max="shotDur" step=".05" required /></label>
              </div>
              <div v-if="patchMode === 'fl2v'">
                <div class="nle-label"><span>桥接动作提示词（可选微调）</span><span>{{ prompt.length }} / 3500</span></div>
                <textarea v-model="prompt" class="nle-textarea" maxlength="3500" rows="3" required />
                <div style="margin-top: 8px;">
                  <div class="nle-label"><span>补拍采样质量</span></div>
                  <select v-model="quality" class="nle-select">
                    <option value="fast">极速 8 步</option>
                    <option value="high">高质 20 步</option>
                  </select>
                </div>
              </div>
              <p v-else style="font-size: 12px; color: var(--muted); line-height: 1.6;">
                将从故障起始前与结束后各抽取一帧完好画面，本地做帧间平滑重绘并自动保留音轨，无需等待云端重拍。
              </p>
            </template>

            <template v-else>
              <div>
                <div class="nle-label">
                  <span>字幕时间轴（0–{{ shotDur }} 秒）</span>
                  <button type="button" class="btn-text" :disabled="cues.length >= 12" @click="addCue"><Plus :size="13" /> 添加</button>
                </div>
                <p v-if="!cues.length" style="font-size: 12px; color: var(--muted);">当前版本暂无字幕。</p>
                <div style="display: grid; gap: 8px; max-height: 220px; overflow: auto;">
                  <div v-for="(cue, index) in cues" :key="index" class="nle-cue">
                    <div class="nle-cue-times">
                      <label><span>开始</span><input v-model.number="cue.start" class="nle-input" type="number" min="0" :max="shotDur" step=".01" required /></label>
                      <label><span>结束</span><input v-model.number="cue.end" class="nle-input" type="number" min="0" :max="shotDur" step=".01" required /></label>
                      <button type="button" class="icon-btn" aria-label="删除字幕" @click="cues.splice(index, 1)"><X :size="14" /></button>
                    </div>
                    <textarea v-model="cue.text" class="nle-textarea" maxlength="150" rows="2" :aria-label="`第 ${index + 1} 条字幕`" required />
                  </div>
                </div>
              </div>
            </template>

            <div>
              <div class="nle-label"><span>音轨处理</span></div>
              <select v-model="audio" class="nle-select">
                <option value="keep">{{ kind === 'video' ? '保留生成音轨' : '使用源音轨' }}</option>
                <option value="mute">整段静音</option>
              </select>
              <p v-if="audio === 'mute'" style="font-size: 12px; color: var(--muted); margin-top: 6px; display: flex; align-items: center; gap: 5px;">
                <VolumeX :size="13" /> 将消除该镜头的环境声与对白。
              </p>
            </div>

            <button class="btn btn-primary" type="submit" :disabled="busy || !!activeJob">
              <LoaderCircle v-if="activeJob" :size="16" class="spin" />
              <Sparkles v-else-if="kind === 'video'" :size="16" />
              <Play v-else :size="16" />
              {{ activeJob ? '镜头处理中…' : kind === 'post' ? '导出候选预览' : kind === 'patch' ? '执行局部补拍' : '生成候选视频' }}
            </button>
          </form>
        </aside>
      </div>

      <section class="nle-timeline" aria-label="片段时间轴">
        <div class="nle-timeline-head">
          <strong>时间轴轨道 · {{ data.shots.length }} 个镜头（00:00 — {{ fmtSec(totalDur) }}）</strong>
          <span>点击任意镜头切片即可在上方 A/B 监视器对比与返工</span>
        </div>
        <div class="nle-track">
          <button
            v-for="(item, idx) in data.shots"
            :key="item.id"
            type="button"
            class="nle-clip"
            :class="{ active: item.id === selected }"
            @click="pickShot(item.id)"
          >
            <img :src="item.poster" alt="" />
            <div class="nle-clip-top">
              <span>#{{ label(item.id) }} · {{ fmtSec(clipStart(idx)) }}</span>
              <span v-if="item.needsReview" style="color: var(--amber);">待复查</span>
              <Check v-else-if="item.approved" :size="12" style="color: var(--success);" />
            </div>
            <div class="nle-clip-title">{{ item.title }}</div>
          </button>
        </div>
      </section>
    </template>

    <div v-else class="startup-box">
      <Clapperboard :size="28" />
      <p>{{ error || '正在载入影棚工作台…' }}</p>
      <button v-if="error" class="btn btn-outline btn-sm" type="button" @click="boot">重新连接</button>
    </div>
  </div>
</template>

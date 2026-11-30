<script setup>
import { computed, onMounted, onUnmounted, ref } from 'vue'
import {
  Activity, Check, CheckCircle2, CircleAlert, Cpu, LoaderCircle,
  RotateCcw, ScanLine, ShieldAlert, Sparkles,
} from '../icons.js'
import RingGauge from './RingGauge.vue'

const props = defineProps({
  novels: { type: Array, default: () => [] },
})

const loading = ref(true)
const runningAll = ref(false)
const busyClip = ref('')
const summary = ref(null)
const utilization = ref(null)
const error = ref('')
const filterStatus = ref('all') // all | hitl | passed
let utilTimer = null

const checkLabels = {
  face_similarity: '人脸相似度',
  scene_similarity: '场景一致性',
  asr_completeness: '台词/CER',
  voice_similarity: '声纹相似度',
  motion_dynamics: '光流动态',
  text_overlay: '字幕污染',
}

function buildPolyline(samples, key) {
  const pts = (samples || []).slice(-60)
  if (pts.length < 2) return ''
  return pts.map((p, i) => {
    const x = (i / Math.max(1, pts.length - 1)) * 280
    const val = p[key] == null ? 0 : Math.max(0, Math.min(100, Number(p[key])))
    const y = 60 - (val / 100) * 54 - 3
    return `${x.toFixed(1)},${y.toFixed(1)}`
  }).join(' ')
}

const gpuLine = computed(() => buildPolyline(utilization.value?.samples, 'gpuPct'))
const cpuLine = computed(() => buildPolyline(utilization.value?.samples, 'cpuPct'))

async function fetchUtilization() {
  try {
    const res = await fetch('/api/system/utilization')
    if (res.ok) utilization.value = await res.json()
  } catch (_) {}
}

const filteredPassages = computed(() => {
  const list = summary.value?.passages || []
  if (filterStatus.value === 'hitl') return list.filter(p => p.needsHumanReview || p.failedCount > 0)
  if (filterStatus.value === 'passed') return list.filter(p => !p.needsHumanReview && p.failedCount === 0)
  return list
})

async function fetchSummary() {
  loading.value = true
  error.value = ''
  try {
    const res = await fetch('/api/qa/summary')
    const data = await res.json()
    if (!res.ok) throw new Error(data.error || '读取质检总览失败')
    summary.value = data
  } catch (err) {
    error.value = err.message
  } finally {
    loading.value = false
  }
}

async function runAllChecks() {
  if (runningAll.value) return
  runningAll.value = true
  error.value = ''
  try {
    const res = await fetch('/api/qa/run-all', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({}),
    })
    const data = await res.json()
    if (!res.ok) throw new Error(data.error || '批量质检失败')
    summary.value = data
  } catch (err) {
    error.value = err.message
  } finally {
    runningAll.value = false
  }
}

async function runPassageCheck(item) {
  if (busyClip.value) return
  busyClip.value = item.clipId
  error.value = ''
  try {
    const res = await fetch(`/api/novels/${item.novelId}/chapters/${item.chapter}/passages/${item.passage}/qa/run`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({}),
    })
    if (!res.ok) throw new Error((await res.json()).error || '质检失败')
    await fetchSummary()
  } catch (err) {
    error.value = err.message
  } finally {
    busyClip.value = ''
  }
}

async function approveHitl(item) {
  if (busyClip.value) return
  busyClip.value = item.clipId
  error.value = ''
  try {
    const res = await fetch(`/api/novels/${item.novelId}/chapters/${item.chapter}/passages/${item.passage}/qa/approve`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ note: '人工质检复核确认放行' }),
    })
    if (!res.ok) throw new Error((await res.json()).error || '人工放行失败')
    await fetchSummary()
  } catch (err) {
    error.value = err.message
  } finally {
    busyClip.value = ''
  }
}

function fmtScore(name, check) {
  if (!check || check.skipped || (check.score == null && check.cer == null && check.hits == null)) return '跳过'
  if (name === 'motion_dynamics') return `${Number(check.score).toFixed(1)}`
  if (name === 'text_overlay') {
    const n = Array.isArray(check.hits) ? check.hits.length : 0
    return n > 0 ? `检出 ${n} 处` : '洁净'
  }
  if (name === 'asr_completeness' && check.cer != null) {
    return `CER ${Math.round(Number(check.cer) * 100)}%`
  }
  return `${Math.round(Number(check.score) * 100)}%`
}

onMounted(() => {
  fetchSummary()
  fetchUtilization()
  utilTimer = setInterval(fetchUtilization, 3000)
})
onUnmounted(() => {
  if (utilTimer) clearInterval(utilTimer)
})
</script>

<template>
  <div class="cloud-main">
    <!-- Top Control & Summary Split (Xiangongyun Console Style) -->
    <section class="console-top-grid">
      <div class="panel action-card">
        <div class="action-card-row">
          <button type="button" class="btn btn-primary" :disabled="runningAll" @click="runAllChecks">
            <LoaderCircle v-if="runningAll" :size="15" class="spin" />
            <Sparkles v-else :size="15" />
            {{ runningAll ? '正在对全部成片镜头执行 5 维体检…' : '一键全量 5 维质检（本地 CPU 离线可跑）' }}
          </button>
          <button type="button" class="btn btn-outline" :disabled="loading || runningAll" @click="fetchSummary">
            <RotateCcw :size="14" :class="{ spin: loading }" /> 刷新报告
          </button>

          <div class="filter-bar">
            <div class="filter-pills">
              <button type="button" class="filter-pill" :class="{ active: filterStatus === 'all' }" @click="filterStatus = 'all'">全部 ({{ summary?.totalPassages ?? 0 }})</button>
              <button type="button" class="filter-pill" :class="{ active: filterStatus === 'hitl' }" @click="filterStatus = 'hitl'">预警 / HITL ({{ summary?.hitlPending ?? 0 }})</button>
              <button type="button" class="filter-pill" :class="{ active: filterStatus === 'passed' }" @click="filterStatus = 'passed'">全通过</button>
            </div>
          </div>
        </div>

        <div class="compliance-banner">
          <ShieldAlert :size="15" class="compliance-banner-icon" />
          <div>
            <strong>工具增强型多模态 Critic 闭环：</strong>
            采用「5 维确定性感知小模型（人脸 &lt; 0.45 / 场景 &lt; 0.55 / 台词尾音截断 / 声纹 &lt; 0.50 / 光流 &lt; 6.0）+ DeepSeek 归因改写自动重拍」架构；超过 {{ summary?.maxRetries ?? 2 }} 次重拍仍不达标自动触发 <b>Human-in-the-Loop</b> 挂起，转交人工单镜返工台确认后放行合片。
          </div>
        </div>
      </div>

      <aside class="panel summary-card">
        <div class="summary-card-head">
          <span class="summary-card-title">质检与拦截统计</span>
          <span class="pill" :class="(summary?.hitlPending ?? 0) > 0 ? 'pill-amber' : 'pill-green'">
            {{ (summary?.hitlPending ?? 0) > 0 ? `${summary.hitlPending} 段待人工复核` : '运行正常' }}
          </span>
        </div>
        <div class="summary-rows">
          <div class="summary-row"><span>已体检镜头总数</span><strong>{{ summary?.totalShots ?? 0 }} 镜</strong></div>
          <div class="summary-row"><span>合格率 / 平均分</span><strong>{{ summary?.passRate ?? 0 }}% · {{ summary?.avgScore ?? 0 }} 分</strong></div>
          <div class="summary-row"><span>拦截预警 / 自愈重拍</span><strong>{{ summary?.failedShots ?? 0 }} 镜 / {{ summary?.autoHealedCount ?? 0 }} 次</strong></div>
        </div>
        <div class="summary-foot">
          <span>重拍上限 <b>{{ summary?.maxRetries ?? 2 }} 次</b></span>
          <span>人脸红线 <b>&lt; {{ summary?.thresholds?.face_similarity ?? 0.45 }}</b></span>
        </div>
      </aside>
    </section>

    <div v-if="error" class="alert alert-error">{{ error }}</div>

    <!-- Live GPU/CPU & 3-Lane Scheduler Utilization Panel (v7 Stage 3) -->
    <section v-if="utilization" class="panel" style="padding: 16px 18px;">
      <div class="console-section-head" style="margin-bottom: 12px;">
        <h2><Activity :size="15" style="color: var(--accent);" /> 算力利用率与三道并行流水线（GPU / CPU / API）</h2>
        <span>每 2 秒自动采样（均值 GPU {{ utilization.summary?.avgGpuPct ?? '—' }}% · CPU {{ utilization.summary?.avgCpuPct ?? '—' }}%）</span>
      </div>
      <div style="display: grid; grid-template-columns: minmax(260px, 1.3fr) repeat(3, minmax(150px, 1fr)); gap: 12px; align-items: stretch;">
        <div class="qa-engine-card" style="display: flex; flex-direction: column; justify-content: space-between;">
          <div style="display: flex; justify-content: space-between; font-size: 12px;">
            <span><b style="color: #16a34a;">● GPU</b> {{ utilization.summary?.latest?.gpuPct ?? '—' }}%</span>
            <span><b style="color: #2563eb;">● CPU</b> {{ utilization.summary?.latest?.cpuPct ?? '—' }}%</span>
            <span class="mono" style="color: var(--muted);" v-if="utilization.summary?.latest?.vramUsedMB != null">
              VRAM {{ Math.round(utilization.summary.latest.vramUsedMB) }}/{{ Math.round(utilization.summary.latest.vramTotalMB || 0) }}MB
            </span>
          </div>
          <svg viewBox="0 0 280 60" style="width: 100%; height: 64px; margin-top: 6px; background: rgba(15,23,42,0.03); border-radius: 6px;">
            <polyline v-if="gpuLine" :points="gpuLine" fill="none" stroke="#16a34a" stroke-width="2" />
            <polyline v-if="cpuLine" :points="cpuLine" fill="none" stroke="#2563eb" stroke-width="2" />
          </svg>
        </div>
        <div v-for="laneKey in ['gpu', 'cpu', 'api']" :key="laneKey" class="qa-engine-card">
          <div style="display: flex; justify-content: space-between; align-items: center;">
            <strong style="font-size: 13px; text-transform: uppercase;">{{ laneKey }} 道</strong>
            <span class="pill" :class="(utilization.scheduler?.lanes?.[laneKey]?.running || 0) > 0 ? 'pill-green' : 'pill-blue'">
              运行中 {{ utilization.scheduler?.lanes?.[laneKey]?.running ?? 0 }}
            </span>
          </div>
          <div class="mono" style="font-size: 11.5px; color: var(--muted); margin-top: 8px; line-height: 1.7;">
            就绪 {{ utilization.scheduler?.lanes?.[laneKey]?.ready ?? 0 }} · 等待 {{ utilization.scheduler?.lanes?.[laneKey]?.pending ?? 0 }}<br />
            完成 {{ utilization.scheduler?.lanes?.[laneKey]?.done ?? 0 }} · 挂起 {{ utilization.scheduler?.lanes?.[laneKey]?.blockedHitl ?? 0 }}
          </div>
        </div>
      </div>
    </section>

    <!-- Deterministic Perception Engines Status Row -->
    <section v-if="summary?.engines" class="panel" style="padding: 16px 18px;">
      <div class="console-section-head" style="margin-bottom: 12px;">
        <h2><Cpu :size="15" style="color: var(--accent);" /> 六维确定性感知工具栈状态（全 CPU 推理）</h2>
        <span>自动优先调用原生重量级模型（InsightFace / CLIP / SenseVoice / CAM++ / OpenCV / RapidOCR），显存 100% 留给 ComfyUI</span>
      </div>
      <div class="qa-engine-grid">
        <div v-for="(eng, key) in summary.engines" :key="key" class="qa-engine-card">
          <div style="display: flex; justify-content: space-between; align-items: center; gap: 6px;">
            <strong style="font-size: 13px; color: var(--ink-strong);">{{ eng.label }}</strong>
            <span class="pill" :class="eng.nativeInstalled ? 'pill-green' : 'pill-blue'" style="font-size: 10.5px;">
              {{ eng.nativeInstalled ? '原生就绪' : '轻量确定性' }}
            </span>
          </div>
          <div class="mono" style="font-size: 11px; color: var(--accent); margin-top: 3px;">{{ eng.preferred }}</div>
          <p style="font-size: 11.5px; color: var(--muted); margin-top: 5px; line-height: 1.5;">{{ eng.rule }}</p>
        </div>
      </div>
    </section>

    <!-- Per-Passage Inspection Reports -->
    <div v-if="loading && !summary" class="panel" style="padding: 36px; text-align: center; color: var(--muted);">
      <LoaderCircle :size="20" class="spin" /> 正在加载质检数据…
    </div>

    <div v-else-if="!filteredPassages.length" class="panel" style="padding: 40px 24px; text-align: center; color: var(--muted);">
      <Activity :size="28" style="color: var(--muted-2); margin-bottom: 8px;" />
      <p style="font-size: 14px; font-weight: 700; color: var(--ink-strong);">尚无质检体检报告</p>
      <p style="font-size: 12.5px; margin-top: 6px;">点击上方蓝色「一键全量 5 维质检」按钮，立即对本地已生成的第 1–3 章全部 72 个真实镜头跑完 5 维体检并生成 DeepSeek 归因报告。</p>
    </div>

    <div v-else class="instance-list">
      <article v-for="item in filteredPassages" :key="item.novelId + item.clipId" class="instance-card">
        <div style="padding: 16px 20px; display: grid; gap: 14px;">
          <div style="display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center; gap: 12px;">
            <div style="display: flex; align-items: center; gap: 10px; flex-wrap: wrap;">
              <strong style="font-size: 15px; color: var(--ink-strong);">第 {{ item.chapter }} 章 · 片段 {{ item.passage }}</strong>
              <span class="pill mono">{{ item.clipId }}</span>
              <span class="pill" :class="item.needsHumanReview ? 'pill-danger' : item.failedCount > 0 ? 'pill-amber' : 'pill-green'">
                {{ item.needsHumanReview ? `HITL 挂起 (${item.hitlShots?.length || item.failedCount} 镜)` : item.humanApproved ? '人工已确认放行' : '全部合格' }}
              </span>
              <span style="font-size: 12px; color: var(--muted);">
                通过 {{ item.passedCount }}/{{ item.totalShots }} 镜 · 综合得分 <strong style="color: var(--ink-strong);">{{ item.overallScore }}</strong>
              </span>
            </div>

            <div style="display: flex; flex-wrap: wrap; gap: 8px;">
              <a :href="item.reworkUrl" class="btn btn-soft-blue btn-sm">
                <ScanLine :size="13" /> 进入单镜返工台
              </a>
              <button
                v-if="item.needsHumanReview"
                type="button"
                class="btn btn-soft-green btn-sm"
                :disabled="busyClip === item.clipId"
                @click="approveHitl(item)"
              >
                <Check :size="13" /> 人工确认放行 (HITL)
              </button>
              <button
                type="button"
                class="btn btn-outline btn-sm"
                :disabled="busyClip === item.clipId"
                @click="runPassageCheck(item)"
              >
                <RotateCcw :size="13" :class="{ spin: busyClip === item.clipId }" /> 重检本段
              </button>
            </div>
          </div>

          <!-- Per-Shot 5-Dimension Table -->
          <div class="qa-shot-list">
            <div v-for="s in item.shots" :key="s.shotIndex" class="qa-shot-row" :class="{ warn: !s.passed }">
              <div class="qa-shot-top">
                <span class="shot-num">SHOT {{ String(s.shotIndex).padStart(2, '0') }}</span>
                <span class="pill" :class="s.passed ? 'pill-green' : s.humanApproved ? 'pill-blue' : 'pill-danger'">
                  {{ s.passed ? `合格 · ${s.overallScore}分` : s.humanApproved ? '人工已放行' : `预警 · ${s.overallScore}分` }}
                </span>
                <span v-if="s.characterId" class="pill mono" style="font-size: 11px;">char:{{ s.characterId }}</span>
                <span v-if="s.sceneId" class="pill mono" style="font-size: 11px;">scene:{{ s.sceneId }}</span>
                <span v-if="s.dialogue" style="font-size: 12px; color: var(--muted); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; max-width: 340px;">
                  「{{ s.dialogue }}」
                </span>
              </div>

              <div class="qa-metrics-row">
                <div
                  v-for="(label, key) in checkLabels"
                  :key="key"
                  class="qa-metric-chip"
                  :class="{
                    fail: s.checks?.[key] && !s.checks[key].passed,
                    skip: s.checks?.[key]?.skipped,
                  }"
                  :title="s.checks?.[key]?.detail || ''"
                >
                  <span>{{ label }}</span>
                  <strong class="tabular">{{ fmtScore(key, s.checks?.[key]) }}</strong>
                </div>
              </div>

              <div v-if="!s.passed && s.attribution?.rootCause" class="qa-attr-box">
                <div style="display: flex; align-items: center; gap: 6px; font-weight: 700; color: #b91c1c;">
                  <CircleAlert :size="13" />
                  <span>Critic 归因诊断（{{ s.attribution.engine }}）：</span>
                </div>
                <p style="margin-top: 3px; color: var(--ink);">{{ s.attribution.rootCause }}</p>
              </div>
            </div>
          </div>
        </div>
      </article>
    </div>
  </div>
</template>

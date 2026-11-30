<script setup>
import { computed, ref } from 'vue'
import {
  ArrowRight, BookOpen, CheckCircle2, Cpu, Film, Layers3,
  ScanLine, Server, Sparkles, Terminal, Users, Volume2,
} from '../icons.js'

const props = defineProps({
  overview: { type: Object, default: null },
  novels: { type: Array, default: () => [] },
  cluster: { type: Object, default: null },
})
const emit = defineEmits(['navigate'])

const scopeTab = ref('public') // public | private
const searchMode = ref('name') // name | author
const query = ref('')
const activeTag = ref('所有标签')
const selectedGpu = ref('4090d-48')
const selectedWorkflowId = ref('h3-v5-scene')

const tags = [
  { label: '所有标签', tone: 'neutral' },
  { label: 'ComfyUI', tone: 'amber' },
  { label: 'MiniMax H3', tone: 'blue' },
  { label: 'Z-Image-Turbo', tone: 'green' },
  { label: '双图参考', tone: 'purple' },
  { label: '演戏声纹', tone: 'rose' },
  { label: '内心 OS', tone: 'cyan' },
  { label: 'VAD 字幕', tone: 'teal' },
  { label: 'DeepSeek', tone: 'indigo' },
  { label: 'FL2V 补拍', tone: 'amber' },
]

const baseWorkflows = [
  {
    id: 'h3-v5-scene',
    name: 'MiniMax_H3_v5_SceneLocked',
    desc: '官方六段式英文提示词 + 双图参考 + 演戏声纹锁定（8 步 Turbo LoRA）',
    author: '镜序核心引擎',
    badge: 'H3',
    badgeBg: '#2563eb',
    tags: ['ComfyUI', 'MiniMax H3', '双图参考', '演戏声纹'],
    specs: { steps: '8 Steps (Turbo LoRA)', cfg: 'BasicGuider 1.0', resolution: '1056×608 · 24fps', speed: '约 28–38 秒 / 镜' },
  },
  {
    id: 'zimage-refgen',
    name: 'Z-Image-Turbo_BF16_RefGen',
    desc: '自动绘制固定场景空镜（1344×768）与无背景人物立绘（832×1216）',
    author: '镜序视觉管线',
    badge: 'ZI',
    badgeBg: '#0f172a',
    tags: ['ComfyUI', 'Z-Image-Turbo', '双图参考'],
    specs: { steps: '8 Steps (BF16)', cfg: 'CFG 1.0 (Lumina2)', resolution: '1344×768 / 832×1216', speed: '约 4–6 秒 / 张' },
  },
  {
    id: 'comfy-base',
    name: 'ComfyUI_v0.45.1_纯净生产版',
    desc: '预装 MiniMaxH3ReferenceToVideo、LoadAudio、Qwen3-4B 常用自定义节点',
    author: '算力基础设施',
    badge: 'C',
    badgeBg: '#1d4ed8',
    tags: ['ComfyUI', 'MiniMax H3'],
    specs: { steps: 'ComfyUI 0.45.1', cfg: 'CUDA 12.4 + PyTorch', resolution: '多卡 SSH 隧道池', speed: '最小负载动态调度' },
  },
  {
    id: 'voiceref-master',
    name: 'VoiceRef_Master_v2.0 声纹引擎',
    desc: '从首镜自动切片提取 3–4.2s 戏剧人声 WAV 母带，支持闭嘴画外音内心 OS',
    author: '音频一致性模块',
    badge: 'VR',
    badgeBg: '#0ea5e9',
    tags: ['演戏声纹', '内心 OS', 'VAD 字幕'],
    specs: { steps: '自动首镜抽取', cfg: '零 Edge-TTS 回退', resolution: '48kHz Mono WAV', speed: '实时本地 FFmpeg' },
  },
  {
    id: 'deepseek-director',
    name: 'DeepSeek_Storyboard_Agent_v5',
    desc: '自动输出结构化 scenes 与 newCharacters 资产清单，强校验原文逐字覆盖',
    author: '分镜编排智能体',
    badge: 'DS',
    badgeBg: '#4f46e5',
    tags: ['DeepSeek', '双图参考', '内心 OS'],
    specs: { steps: 'JSON Schema 强约束', cfg: '4 轮自动纠偏重试', resolution: '5s≤14字 / 8s≤26字', speed: '约 6–12 秒 / 片段' },
  },
  {
    id: 'fl2v-rework',
    name: 'FL2V_Patch_Rework_Studio',
    desc: '单镜 A/B 双屏对比返工，支持坏帧本地平滑擦除与首尾帧区间桥接补拍',
    author: '返工精修工作台',
    badge: 'FX',
    badgeBg: '#7c3aed',
    tags: ['FL2V 补拍', 'VAD 字幕', 'ComfyUI'],
    specs: { steps: 'Blend / FL2V 双模式', cfg: '保留原音轨 + 幂等缓存', resolution: '帧级区间定位', speed: '本地修补 < 2 秒' },
  },
]

const recommendedPresets = [
  {
    id: 'preset-santi',
    title: '【官方标杆】长篇硬核科幻全自动连载方案 · 三体 v5',
    author: '@镜序实验室',
    metric: '动态 +88%',
    desc: '实测第 1–3 章零换脸、零跳景：自动挂载作战室/宏量子实验室空镜与角色演戏声纹母带，支持第 4–384 章一键补图生产。',
    tags: ['MiniMax H3', 'Z-Image-Turbo', '双图参考'],
    target: 'console',
  },
  {
    id: 'preset-shortdrama',
    title: '爆款红果短剧双切镜快节奏模板（5s 强情绪）',
    author: '@分镜导演组',
    metric: '8-Step 极速',
    desc: '内置 [Shot 1] 大动作推镜 + [Shot 2] 00:03.200 震惊反打节奏，禁用单镜随机 BGM，原生闭嘴内心 OS 混响直出。',
    tags: ['DeepSeek', '内心 OS', '演戏声纹'],
    target: 'console',
  },
  {
    id: 'preset-qc-rework',
    title: '单镜精修与工业级质检闭环方案（返工影棚）',
    author: '@质量工程团队',
    metric: '0 重复算力',
    desc: '结合内容指纹幂等缓存账本与 A/B 双屏监视器，支持单镜微调提示词、局部坏帧平滑修复及字幕时间轴校准。',
    tags: ['FL2V 补拍', 'VAD 字幕'],
    target: 'videos',
  },
]

const gpuOptions = computed(() => {
  const healthy = props.cluster?.healthyCount ?? 0
  return [
    { id: '4090d-48', name: '4090 D', mem: '48G', status: healthy > 0 ? `${healthy} 卡在线` : '待建立隧道', online: healthy > 0 },
    { id: '4090d-24', name: '4090 D', mem: '24G', status: healthy > 0 ? '支持 8-Step' : '待建立隧道', online: healthy > 0 },
    { id: '4090-24', name: '4090', mem: '24G', status: '多卡集群兼容', online: false },
    { id: 'local-demo', name: '本地演示', mem: 'CPU', status: '随时可用', online: true },
  ]
})

const filteredWorkflows = computed(() => {
  const q = query.value.trim().toLowerCase()
  return baseWorkflows.filter(w => {
    if (activeTag.value !== '所有标签' && !w.tags.includes(activeTag.value)) return false
    if (!q) return true
    return searchMode.value === 'author'
      ? w.author.toLowerCase().includes(q)
      : (w.name.toLowerCase().includes(q) || w.desc.toLowerCase().includes(q))
  })
})

const selectedWorkflow = computed(() =>
  baseWorkflows.find(w => w.id === selectedWorkflowId.value) || baseWorkflows[0]
)

const activeGpu = computed(() =>
  gpuOptions.value.find(g => g.id === selectedGpu.value) || gpuOptions.value[0]
)
</script>

<template>
  <div class="market-wrap">
    <div class="market-grid">
      <!-- Left Main Catalog Column -->
      <div class="market-main">
        <!-- Search & Scope Toolbar (Exact Xiangongyun Market Top Bar) -->
        <div class="market-search-bar">
          <div class="filter-pills">
            <button type="button" class="filter-pill" :class="{ active: scopeTab === 'public' }" @click="scopeTab = 'public'">公开工作流</button>
            <button type="button" class="filter-pill" :class="{ active: scopeTab === 'private' }" @click="scopeTab = 'private'">私有资产</button>
          </div>
          <div class="filter-pills">
            <button type="button" class="filter-pill" :class="{ active: searchMode === 'name' }" @click="searchMode = 'name'">工作流名</button>
            <button type="button" class="filter-pill" :class="{ active: searchMode === 'author' }" @click="searchMode = 'author'">模块归属</button>
          </div>
          <div class="market-search-input-wrap">
            <input
              v-model="query"
              type="search"
              class="field-input"
              placeholder="请输入检索关键词，如 MiniMax H3、Z-Image、声纹…"
            />
          </div>
          <button type="button" class="btn btn-outline btn-sm" @click="query = ''; activeTag = '所有标签'">重置筛选</button>
        </div>

        <!-- Private Assets Section -->
        <section class="market-section">
          <div class="market-section-title">
            <BookOpen :size="15" style="color: var(--muted);" />
            <span>私有工程资产</span>
            <span class="pill" style="margin-left: 4px;">{{ novels.length }} 个托管工程</span>
          </div>

          <div v-if="novels.length" class="market-private-row">
            <div v-for="book in novels" :key="book.id" class="market-private-chip">
              <div>
                <strong>《{{ book.title }}》</strong>
                <span>{{ book.chapterCount || 0 }} 章 · {{ book.characterCount || 0 }} 角色 · {{ overview?.sceneCount ?? 0 }} 场景底图</span>
              </div>
              <a :href="`/novels/${book.id}`" class="btn btn-soft-blue btn-sm">打开导演台</a>
            </div>
          </div>
          <div v-else class="market-empty-box">暂无私有工程镜像，可在控制台导入小说原稿创建</div>
        </section>

        <!-- Base Pipelines / Models Section -->
        <section v-if="scopeTab === 'public'" class="market-section">
          <div class="market-section-title">
            <Layers3 :size="15" style="color: var(--ink-strong);" />
            <span>基础管线镜像</span>
          </div>

          <div class="market-tag-cloud">
            <button
              v-for="t in tags"
              :key="t.label"
              type="button"
              class="market-tag"
              :class="[`tag-${t.tone}`, { active: activeTag === t.label }]"
              @click="activeTag = t.label"
            >
              {{ t.label }}
            </button>
          </div>

          <div class="market-card-grid">
            <button
              v-for="wf in filteredWorkflows"
              :key="wf.id"
              type="button"
              class="market-wf-card"
              :class="{ selected: wf.id === selectedWorkflowId }"
              @click="selectedWorkflowId = wf.id"
            >
              <span class="market-wf-icon" :style="{ background: wf.badgeBg }">{{ wf.badge }}</span>
              <div class="market-wf-body">
                <strong class="market-wf-name">{{ wf.name }}</strong>
                <p class="market-wf-desc">{{ wf.desc }}</p>
              </div>
            </button>
          </div>
        </section>

        <!-- Recommended Production Presets -->
        <section class="market-section">
          <div class="market-section-title">
            <Sparkles :size="15" style="color: var(--accent);" />
            <span>推荐短剧生产方案</span>
          </div>

          <div class="market-preset-grid">
            <article v-for="p in recommendedPresets" :key="p.id" class="panel market-preset-card">
              <div class="market-preset-top">
                <span class="market-preset-avatar"><Film :size="18" /></span>
                <div style="min-width: 0; flex: 1;">
                  <div class="market-preset-title">
                    <CheckCircle2 :size="13" style="color: var(--success); flex-shrink: 0;" />
                    <span>{{ p.title }}</span>
                  </div>
                  <div class="market-preset-sub">
                    <span>{{ p.author }}</span>
                    <strong class="tabular">{{ p.metric }}</strong>
                  </div>
                </div>
              </div>
              <p class="market-preset-desc">{{ p.desc }}</p>
              <div class="market-preset-foot">
                <div style="display: flex; flex-wrap: wrap; gap: 5px;">
                  <span v-for="tag in p.tags" :key="tag" class="pill" style="font-size: 11px;">{{ tag }}</span>
                </div>
                <button
                  type="button"
                  class="btn-text"
                  @click="p.target === 'videos' ? (window.location.href = '/videos') : emit('navigate', 'console')"
                >
                  使用方案 <ArrowRight :size="12" />
                </button>
              </div>
            </article>
          </div>
        </section>
      </div>

      <!-- Right Sticky Configuration Panel (Exact Xiangongyun Right Sidebar!) -->
      <aside class="panel market-config-aside" aria-label="算力与工作流配置">
        <div class="market-aside-block">
          <div class="market-aside-label">GPU 算力型号</div>
          <div class="market-gpu-grid">
            <button
              v-for="g in gpuOptions"
              :key="g.id"
              type="button"
              class="market-gpu-btn"
              :class="{ selected: selectedGpu === g.id }"
              @click="selectedGpu = g.id"
            >
              <div class="market-gpu-top">
                <strong>{{ g.name }}</strong>
                <span class="mono">{{ g.mem }}</span>
              </div>
              <span class="market-gpu-status" :class="{ online: g.online }">{{ g.status }}</span>
            </button>
          </div>
        </div>

        <div class="market-aside-block">
          <div class="market-aside-label">已选基础镜像</div>
          <div class="market-selected-box">
            <span class="market-wf-icon sm" :style="{ background: selectedWorkflow.badgeBg }">{{ selectedWorkflow.badge }}</span>
            <div style="min-width: 0;">
              <strong>{{ selectedWorkflow.name }}</strong>
              <span>{{ selectedWorkflow.author }}</span>
            </div>
          </div>
        </div>

        <div class="market-aside-block">
          <div class="market-aside-label">管线规格与参数</div>
          <div class="market-spec-box">
            <div class="summary-row"><span>目标算力</span><strong>{{ activeGpu.name }} {{ activeGpu.mem }}</strong></div>
            <div class="summary-row"><span>采样步数</span><strong>{{ selectedWorkflow.specs.steps }}</strong></div>
            <div class="summary-row"><span>引导配置</span><strong>{{ selectedWorkflow.specs.cfg }}</strong></div>
            <div class="summary-row"><span>输出规格</span><strong>{{ selectedWorkflow.specs.resolution }}</strong></div>
            <div class="summary-row"><span>实测耗时</span><strong style="color: var(--accent);">{{ selectedWorkflow.specs.speed }}</strong></div>
          </div>
        </div>

        <button type="button" class="btn btn-primary" style="width: 100%;" @click="emit('navigate', 'console')">
          前往控制台部署生产 <ArrowRight :size="15" />
        </button>

        <div class="market-aside-note">
          <Server :size="14" style="color: var(--accent); flex-shrink: 0; margin-top: 2px;" />
          <span><strong>算力调度提示：</strong>通过 <code class="mono">cloud_multi_gpu.py</code> 映射云端 8188 端口至本地 18188 后，所有节点自动热加入算力池，无需重启服务。</span>
        </div>
      </aside>
    </div>
  </div>
</template>

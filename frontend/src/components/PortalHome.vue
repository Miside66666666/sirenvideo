<script setup>
import { computed } from 'vue'
import {
  Activity, ArrowRight, BookOpen, CheckCircle2, Cpu, Database, Film,
  Layers3, Play, ScanLine, Server, ShieldAlert, Sparkles, Users, Volume2,
} from '../icons.js'

const props = defineProps({
  overview: { type: Object, default: null },
  novels: { type: Array, default: () => [] },
  cluster: { type: Object, default: null },
})
const emit = defineEmits(['navigate', 'open-upload'])

const primaryNovel = computed(() => props.novels[0] || null)
const healthyNodes = computed(() => props.cluster?.healthyCount ?? props.overview?.cluster?.healthyCount ?? 0)
const configuredNodes = computed(() => props.cluster?.configured ?? props.overview?.cluster?.configured ?? 0)

const pipelineStages = [
  {
    step: '01',
    title: '电影级语义拆章与资产声明',
    desc: 'DeepSeek 分镜导演自动按短剧节奏切分镜头，同步申报新登场角色与固定物理场景 ID，强制原文逐字对齐。',
    tag: 'storyboard.py',
    tone: 'blue',
  },
  {
    step: '02',
    title: 'Z-Image-Turbo 缺图全自动补齐',
    desc: '流水线自动扫描场景库与角色库，缺失的空镜底图与无背景人像立绘由云端 8 步文生图 4–6 秒自动绘制落盘。',
    tag: 'Z-Image BF16',
    tone: 'indigo',
  },
  {
    step: '03',
    title: 'MiniMax H3 双图 + 演戏声纹锁定',
    desc: '挂载 ref_image_1 角色立绘 + ref_image_2 固定空镜 + 演戏声纹 WAV 母带，实现跨镜头不换脸、房间不跳戏、内心 OS 同声纹。',
    tag: 'H3 8-Step LoRA',
    tone: 'green',
  },
  {
    step: '04',
    title: 'VAD 字幕精准切卡与单镜返工',
    desc: '自动识别人声起止窗口，≤14 字电影级切卡防截断；支持多卡并行渲染、内容指纹幂等复用及局部 FL2V 补拍。',
    tag: 'FFmpeg + DAG',
    tone: 'amber',
  },
]

const specs = [
  { label: '视频生成核心', value: 'MiniMax H3 (8-Step Turbo LoRA · BasicGuider CFG=1.0)' },
  { label: '参考底图引擎', value: 'Z-Image-Turbo BF16 + Qwen3-4B (Lumina2) + AE VAE' },
  { label: '云端算力规格', value: 'NVIDIA RTX 4090 D 24GB / 48GB · ComfyUI v0.45.1' },
  { label: '声纹与字幕管线', value: '首镜戏剧人声 WAV 母带抽取 + VAD 语音窗 ≤14 字切卡' },
]
</script>

<template>
  <div class="portal-wrap">
    <!-- Hero Section (Xiangongyun Formal Enterprise Cloud Style) -->
    <section class="portal-hero">
      <div class="portal-hero-inner">
        <div class="portal-hero-left">
          <div class="portal-kicker">
            <span class="status-dot online"></span>
            <span>镜序云 Studio v5.0 · 固定场景双图锁定与演戏声纹全自动管线</span>
          </div>
          <h1>面向长篇小说的工业级<br />AI 影视算力生产平台</h1>
          <p class="portal-hero-desc">
            打通「长篇文本拆章 → 新场景/新角色自动绘图 → MiniMax H3 双图参考与声纹锁定渲染 → 整章自动合片与单镜精修」全链路，专为高质量 AI 短剧生产与分布式 GPU 算力调度打造。
          </p>
          <div class="portal-hero-cta">
            <button type="button" class="btn btn-primary portal-cta-lg" @click="emit('navigate', 'console')">
              进入生产控制台 <ArrowRight :size="16" />
            </button>
            <button type="button" class="btn btn-outline portal-cta-lg" @click="emit('navigate', 'market')">
              <Layers3 :size="15" /> 工作流与模型广场
            </button>
            <a href="/videos" class="btn btn-outline portal-cta-lg">
              <Play :size="15" /> 追剧看片馆
            </a>
          </div>

          <div class="portal-kpi-strip">
            <div class="portal-kpi">
              <strong class="tabular">{{ overview?.totalChapters ?? primaryNovel?.chapterCount ?? 384 }}</strong>
              <span>托管小说章节</span>
            </div>
            <div class="portal-kpi-sep"></div>
            <div class="portal-kpi">
              <strong class="tabular">{{ overview?.sceneCount ?? 0 }}</strong>
              <span>固定场景底图</span>
            </div>
            <div class="portal-kpi-sep"></div>
            <div class="portal-kpi">
              <strong class="tabular">{{ overview?.voiceRefCount ?? 0 }}</strong>
              <span>演戏声纹母带</span>
            </div>
            <div class="portal-kpi-sep"></div>
            <div class="portal-kpi">
              <strong class="tabular">{{ overview?.ledger?.readyEntries ?? 0 }}</strong>
              <span>幂等缓存镜头</span>
            </div>
          </div>
        </div>

        <!-- Right Live Architecture Status Card -->
        <div class="portal-hero-card">
          <div class="portal-card-head">
            <div>
              <span class="portal-card-title">实时算力与管线状态</span>
              <p>ComfyUI 分布式推理网关 · 最小负载路由</p>
            </div>
            <span class="pill" :class="healthyNodes > 0 ? 'pill-green' : 'pill-blue'">
              {{ healthyNodes > 0 ? `${healthyNodes}/${configuredNodes} 卡在线` : '本地演示就绪' }}
            </span>
          </div>

          <div class="portal-metric-grid">
            <div class="portal-metric-tile">
              <span class="portal-metric-label">画面动态幅度实测</span>
              <strong class="tabular" style="color: var(--accent);">12.34 → 23.17</strong>
              <small>官方六段式 + 双切镜 (+88%)</small>
            </div>
            <div class="portal-metric-tile">
              <span class="portal-metric-label">Z-Image 底图耗时</span>
              <strong class="tabular" style="color: var(--success);">4 – 6 s</strong>
              <small>8 步 BF16 固定空镜/立绘</small>
            </div>
            <div class="portal-metric-tile">
              <span class="portal-metric-label">已成片章节 / 片段</span>
              <strong class="tabular">{{ overview?.readyChapters ?? 0 }} 章 · {{ overview?.readyPassages ?? 0 }} 段</strong>
              <small>支持整章无缝连播与返工</small>
            </div>
            <div class="portal-metric-tile">
              <span class="portal-metric-label">算力指纹复用命中</span>
              <strong class="tabular">{{ overview?.ledger?.totalCacheHits ?? 0 }} 次</strong>
              <small>零重复推理 · 断点续跑</small>
            </div>
          </div>

          <div class="portal-card-foot">
            <div class="portal-card-foot-item">
              <CheckCircle2 :size="14" style="color: var(--success);" />
              <span>v5 自动补齐缺失场景与新角色立绘</span>
            </div>
            <button type="button" class="btn-text" @click="emit('navigate', 'cluster')">
              查看 GPU 节点 <ArrowRight :size="13" />
            </button>
          </div>
        </div>
      </div>
    </section>

    <!-- Core 4-Stage Pipeline Architecture -->
    <section class="portal-section">
      <div class="portal-section-head">
        <div>
          <span class="portal-eyebrow">ARCHITECTURE · V5 AUTOMATION</span>
          <h2>全自动影视生产四阶段架构</h2>
        </div>
        <button type="button" class="btn btn-outline btn-sm" @click="emit('navigate', 'market')">
          浏览全部基础镜像与方案 <ArrowRight :size="13" />
        </button>
      </div>

      <div class="portal-stage-grid">
        <article v-for="st in pipelineStages" :key="st.step" class="panel portal-stage-card">
          <div class="portal-stage-top">
            <span class="portal-stage-num mono">{{ st.step }}</span>
            <span class="pill" :class="`pill-${st.tone === 'indigo' ? 'blue' : st.tone}`">{{ st.tag }}</span>
          </div>
          <h3>{{ st.title }}</h3>
          <p>{{ st.desc }}</p>
        </article>
      </div>
    </section>

    <!-- Real Disk Assets Showcase (Scenes + Voice Masters) -->
    <section v-if="(overview?.scenes?.length || overview?.voices?.length)" class="portal-section">
      <div class="portal-section-head">
        <div>
          <span class="portal-eyebrow">LIVE ASSETS · PRODUCTION DATA</span>
          <h2>实时沉淀资产预览（固定场景底图 & 演戏声纹母带）</h2>
        </div>
        <button type="button" class="btn btn-outline btn-sm" @click="emit('navigate', 'assets')">
          打开完整资产中心 <ArrowRight :size="13" />
        </button>
      </div>

      <div class="portal-assets-split">
        <div class="panel portal-asset-box">
          <div class="portal-asset-box-head">
            <strong><Layers3 :size="15" style="color: var(--accent);" /> 固定场景空镜库（ref_image_2）</strong>
            <span class="pill pill-blue">{{ overview.scenes.length }} 张就绪</span>
          </div>
          <div v-if="overview.scenes.length" class="portal-scene-grid">
            <div v-for="sc in overview.scenes.slice(0, 4)" :key="sc.novelId + sc.id" class="portal-scene-card">
              <div class="portal-scene-thumb">
                <img :src="sc.imageUrl" :alt="sc.id" loading="lazy" />
              </div>
              <div class="portal-scene-meta">
                <strong class="mono">{{ sc.id }}</strong>
                <span>{{ sc.novelTitle }}</span>
              </div>
            </div>
          </div>
          <p v-else class="portal-empty-tip">运行 v5 自动化管线后，自动生成的固定场景空镜将展示在此处。</p>
        </div>

        <div class="panel portal-asset-box">
          <div class="portal-asset-box-head">
            <strong><Volume2 :size="15" style="color: var(--success);" /> 角色演戏声纹母带（ref_audio_1）</strong>
            <span class="pill pill-green">{{ overview.voices.length }} 份母带</span>
          </div>
          <div v-if="overview.voices.length" class="portal-voice-list">
            <div v-for="vc in overview.voices.slice(0, 5)" :key="vc.novelId + vc.id" class="portal-voice-row">
              <div class="portal-voice-info">
                <strong>{{ vc.name }}</strong>
                <span class="mono">{{ vc.id }}_voice.wav</span>
              </div>
              <audio :src="vc.voiceRefUrl" controls preload="none" class="portal-audio" />
            </div>
          </div>
          <p v-else class="portal-empty-tip">首镜生成后自动抽取 3–4.2s 戏剧人声 WAV 母带，确保全书对白与内心 OS 音色一致。</p>
        </div>
      </div>
    </section>

    <!-- Cloud Compute & Technical Spec Table -->
    <section class="portal-section">
      <div class="panel portal-spec-panel">
        <div class="portal-spec-left">
          <span class="portal-eyebrow">INFRASTRUCTURE · COMPUTE SPECS</span>
          <h2>云端 GPU 算力与模型规格说明</h2>
          <p>
            面向高校答辩展示与商业短剧工作室，提供透明可控的推理参数配置与本地/云端混合部署能力。支持通过 SSH 端口映射热接入单卡或多卡 RTX 4090 D 集群。
          </p>
          <div style="display: flex; flex-wrap: wrap; gap: 10px; margin-top: 16px;">
            <button type="button" class="btn btn-primary btn-sm" @click="emit('navigate', 'console')">
              管理小说项目实例
            </button>
            <button type="button" class="btn btn-outline btn-sm" @click="emit('open-upload')">
              导入新小说原稿
            </button>
            <a v-if="primaryNovel" :href="`/novels/${primaryNovel.id}`" class="btn btn-outline btn-sm">
              直接进入《{{ primaryNovel.title }}》导演台
            </a>
          </div>
        </div>

        <div class="portal-spec-table">
          <div v-for="row in specs" :key="row.label" class="portal-spec-row">
            <span>{{ row.label }}</span>
            <strong>{{ row.value }}</strong>
          </div>
        </div>
      </div>
    </section>
  </div>
</template>

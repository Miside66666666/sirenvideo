<script setup>
import { computed, onMounted, onUnmounted, ref } from 'vue'
import {
  Activity, ArrowDownToLine, ArrowLeft, BookOpen, Check, CheckCircle2,
  Clock, Copy, Cpu, Database, Film, FolderOpen, HardDrive, Hash, Layers3, LayoutGrid,
  Plus, RotateCcw, ScanLine, Server, ShieldAlert, Sparkles, Terminal, Users, Volume2, X,
} from './icons.js'
import Workbench from './Workbench.vue'
import Chapters from './components/Chapters.vue'
import Characters from './components/Characters.vue'
import Theater from './components/Theater.vue'
import RingGauge from './components/RingGauge.vue'
import PortalHome from './components/PortalHome.vue'
import WorkflowMarket from './components/WorkflowMarket.vue'
import AssetCenter from './components/AssetCenter.vue'
import QualityCenter from './components/QualityCenter.vue'

const route = /^\/novels\/([a-z0-9]+)(?:\/(videos)|\/clips\/([a-z0-9-]+))?\/?$/.exec(window.location.pathname)
const novelId = route?.[1]
const isNovelVideos = route?.[2] === 'videos'
const clipId = route?.[3]
const showVideosHome = /^\/videos\/?$/.test(window.location.pathname)
const params = new URLSearchParams(window.location.search)
const tabParam = params.get('tab')
const initialTab = isNovelVideos || tabParam === 'videos' ? 'videos' : tabParam === 'characters' ? 'characters' : 'chapters'

function resolveTopSection(pathname, search) {
  if (pathname === '/console' || pathname === '/console/') return 'console'
  if (pathname === '/market' || pathname === '/market/') return 'market'
  if (pathname === '/assets' || pathname === '/assets/') return 'assets'
  if (pathname === '/cluster' || pathname === '/cluster/') return 'cluster'
  if (pathname === '/qa' || pathname === '/qa/') return 'qa'
  const view = new URLSearchParams(search).get('view')
  if (view === 'cluster') return 'cluster'
  if (view === 'console') return 'console'
  if (view === 'market') return 'market'
  if (view === 'assets') return 'assets'
  if (view === 'qa') return 'qa'
  return 'portal'
}

const isTopRoute = !novelId && !clipId && !showVideosHome && /^\/(console|market|assets|cluster|qa)?\/?$/.test(window.location.pathname)
const topSection = ref(isTopRoute ? resolveTopSection(window.location.pathname, window.location.search) : 'console')

const novelUrl = (id, tab) => `/novels/${id}${tab === 'videos' ? '/videos' : tab ? `?tab=${tab}` : ''}`
const clipUrl = (id, clip) => `/novels/${id}/clips/${clip}`
const apiPath = '/api' + (clipId ? clipUrl(novelId, clipId) : novelId ? `/novels/${novelId}` : '/novels')

const novels = ref([])
const novel = ref(null)
const characters = ref([])
const overview = ref(null)
const storyModel = ref('')
const videoMode = ref('demo')
const cluster = ref(null)
const ledger = ref(null)
const clusterLoading = ref(false)
const activeTab = ref(initialTab)
const projectFilter = ref('all')
const showTasks = ref(false)
const copiedId = ref('')
const error = ref('')
const loaded = ref(false)
const uploading = ref(false)
const uploadError = ref('')
const uploadDialog = ref(null)
const file = ref(null)
const title = ref('')

const isFullWidthPage = computed(() => isTopRoute && (topSection.value === 'portal' || topSection.value === 'market'))
const sizeLabel = size => !size ? '—' : size >= 1024 ** 2 ? (size / 1024 ** 2).toFixed(1) + ' MB' : Math.max(1, Math.round(size / 1024)) + ' KB'
const typeLabel = computed(() => novel.value?.source?.name.split('.').pop()?.toUpperCase())
const primaryNovel = computed(() => novel.value || novels.value[0] || null)

const filteredNovels = computed(() => {
  if (projectFilter.value === 'clips') return novels.value.filter(b => (b.clips?.length || 0) > 0)
  if (projectFilter.value === 'chars') return novels.value.filter(b => (b.characterCount || 0) > 0)
  return novels.value
})

const gpuOnlinePct = computed(() => {
  if (!cluster.value || !cluster.value.configured) return 0
  return Math.round((cluster.value.healthyCount / cluster.value.configured) * 100)
})

const vramUsedPct = computed(() => {
  const nodes = cluster.value?.nodes || []
  const healthy = nodes.find(n => n.healthy && n.vramTotalGB)
  if (!healthy) return 0
  const used = Math.max(0, (healthy.vramTotalGB || 0) - (healthy.vramFreeGB || 0))
  return Math.round((used / healthy.vramTotalGB) * 100)
})

const primaryGpuName = computed(() => {
  const nodes = cluster.value?.nodes || []
  const healthy = nodes.find(n => n.healthy && n.gpuName)
  if (healthy?.gpuName) return healthy.gpuName.replace(/^cuda:\d+\s*/i, '').replace(/NVIDIA\s+/i, '').slice(0, 26)
  return videoMode.value === 'comfy' ? 'RTX 4090 D × 1' : '本地演示模式'
})

const cacheHitPct = computed(() => {
  if (!ledger.value) return 0
  const entries = Number(ledger.value.readyEntries || 0)
  const hits = Number(ledger.value.totalCacheHits || 0)
  if (!entries && !hits) return 0
  return Math.min(100, Math.round(((hits + entries) / Math.max(1, entries + hits + 4)) * 100))
})

function navigateSection(section, event) {
  const targetPath = section === 'portal' ? '/' : `/${section}`
  if (isTopRoute) {
    event?.preventDefault?.()
    topSection.value = section
    if (window.location.pathname !== targetPath) {
      window.history.pushState({ section }, '', targetPath)
    }
    window.scrollTo({ top: 0, behavior: 'smooth' })
  } else {
    window.location.assign(targetPath)
  }
}

function onPopState() {
  if (isTopRoute) {
    topSection.value = resolveTopSection(window.location.pathname, window.location.search)
  }
}

function copyText(id) {
  if (!navigator.clipboard) return
  navigator.clipboard.writeText(String(id)).then(() => {
    copiedId.value = String(id)
    window.setTimeout(() => { if (copiedId.value === String(id)) copiedId.value = '' }, 1600)
  }).catch(() => {})
}

async function readJson(response) {
  if (!response.headers.get('Content-Type')?.includes('application/json')) throw new Error('无法连接后端服务。')
  const data = await response.json()
  if (!response.ok) throw new Error(data.error || '请求失败，请重试。')
  return data
}

async function refreshCharacters() {
  if (!novelId || clipId) return
  try {
    const res = await readJson(await fetch(`/api/novels/${novelId}/characters`))
    characters.value = res.characters || []
    if (novel.value) novel.value.characterCount = characters.value.length
  } catch {
    characters.value = []
  }
}

async function refreshCluster() {
  if (clusterLoading.value) return
  clusterLoading.value = true
  try {
    const [cRes, lRes, oRes] = await Promise.all([
      fetch('/api/cluster').then(r => r.ok ? r.json() : null).catch(() => null),
      fetch('/api/ledger').then(r => r.ok ? r.json() : null).catch(() => null),
      fetch('/api/overview').then(r => r.ok ? r.json() : null).catch(() => null),
    ])
    cluster.value = cRes
    ledger.value = lRes
    if (oRes) overview.value = oRes
  } catch {
    cluster.value = null
  } finally {
    clusterLoading.value = false
  }
}

async function loadCatalog() {
  error.value = ''
  try {
    if (clipId) return
    if (showVideosHome) {
      refreshCluster()
      return
    }
    if (!isTopRoute && !novelId) throw new Error('找不到这个页面。')
    const data = await readJson(await fetch(apiPath))
    if (novelId) {
      novel.value = data
      await refreshCharacters()
    } else {
      novels.value = data.novels
      storyModel.value = data.storyModel || ''
      videoMode.value = data.mode || 'demo'
    }
    refreshCluster()
  } catch (problem) {
    error.value = problem.message
  } finally {
    loaded.value = true
  }
}

function openUpload() {
  const form = uploadDialog.value?.querySelector('form')
  form?.reset()
  file.value = null
  title.value = ''
  uploadError.value = ''
  uploadDialog.value?.showModal()
}

function closeUpload() {
  if (!uploading.value) uploadDialog.value?.close()
}

function selectFile(event) {
  file.value = event.target.files[0] || null
  if (file.value && !title.value.trim()) title.value = file.value.name.replace(/\.[^.]+$/, '')
}

async function upload() {
  if (!file.value || uploading.value) return
  uploadError.value = ''
  if (!/\.(txt|md|pdf)$/i.test(file.value.name) || !file.value.size || file.value.size > 25 * 1024 ** 2) {
    uploadError.value = '请选择 25 MB 以内的 TXT、Markdown 或 PDF 文件。'
    return
  }
  uploading.value = true
  try {
    const created = await readJson(await fetch('/api/novels', {
      method: 'POST',
      headers: {
        'Content-Type': 'application/octet-stream',
        'X-File-Name': encodeURIComponent(file.value.name),
        'X-Novel-Title': encodeURIComponent(title.value),
      },
      body: file.value,
    }))
    window.location.assign(novelUrl(created.id))
  } catch (problem) {
    uploadError.value = problem.message
  } finally {
    uploading.value = false
  }
}

function nodeVramPct(node) {
  if (!node.healthy || !node.vramTotalGB) return 0
  return Math.round(((node.vramTotalGB - (node.vramFreeGB || 0)) / node.vramTotalGB) * 100)
}

onMounted(() => {
  loadCatalog()
  window.addEventListener('popstate', onPopState)
})
onUnmounted(() => {
  window.removeEventListener('popstate', onPopState)
})
</script>

<template>
  <Workbench v-if="clipId" :api-path="apiPath" :novel-url="novelUrl(novelId)" />

  <div v-else class="cloud-shell">
    <!-- Unified Xiangongyun Enterprise White Top Navigation Bar -->
    <header class="cloud-topbar">
      <a href="/" class="cloud-brand" aria-label="镜序云台首页" @click="navigateSection('portal', $event)">
        <span class="cloud-brand-mark"><ScanLine :size="17" :stroke-width="2.3" /></span>
        <span>镜序云</span>
        <span class="cloud-brand-sub">Studio</span>
      </a>

      <nav class="cloud-topnav" aria-label="主导航">
        <a
          href="/"
          class="cloud-topnav-link"
          :class="{ active: isTopRoute && topSection === 'portal' }"
          @click="navigateSection('portal', $event)"
        >
          官网首页
        </a>
        <a
          href="/market"
          class="cloud-topnav-link"
          :class="{ active: isTopRoute && topSection === 'market' }"
          @click="navigateSection('market', $event)"
        >
          工作流广场
        </a>
        <a
          href="/assets"
          class="cloud-topnav-link"
          :class="{ active: isTopRoute && topSection === 'assets' }"
          @click="navigateSection('assets', $event)"
        >
          资产中心
        </a>
        <a
          href="/qa"
          class="cloud-topnav-link"
          :class="{ active: isTopRoute && topSection === 'qa' }"
          @click="navigateSection('qa', $event)"
        >
          Critic 质检
        </a>
        <a href="/videos" class="cloud-topnav-link" :class="{ active: showVideosHome || (novel && activeTab === 'videos') }">
          追剧看片馆
        </a>
        <a v-if="novel" :href="novelUrl(novel.id)" class="cloud-topnav-link active">
          《{{ novel.title }}》工作台
        </a>
      </nav>

      <div class="cloud-topbar-right">
        <button
          type="button"
          class="telemetry-pill"
          :title="cluster?.nodes?.map(n => `${n.url}: ${n.healthy ? `在线(${n.running}运行/${n.pending}排队)` : '离线'}`).join(' | ') || '点击探测算力节点'"
          @click="refreshCluster"
        >
          <span class="status-dot" :class="cluster?.healthyCount > 0 ? 'online' : 'warn'"></span>
          <span>{{ clusterLoading ? '探测中' : cluster?.healthyCount > 0 ? `${cluster.healthyCount} 卡在线` : '0 卡在线' }}</span>
          <span class="telemetry-sep"></span>
          <span>{{ ledger ? `缓存 ${ledger.readyEntries || 0} 镜` : videoMode === 'comfy' ? 'H3 8-Step' : '本地模式' }}</span>
        </button>

        <a
          href="/console"
          class="console-badge-btn"
          :class="{ active: (isTopRoute && (topSection === 'console' || topSection === 'cluster')) || !!novel }"
          @click="navigateSection('console', $event)"
        >
          控制台
        </a>

        <span class="user-chip">
          <span class="user-avatar">镜</span>
          <span>导演工作空间</span>
        </span>
      </div>
    </header>

    <!-- Full-Width Official Portal Home OR Workflow Marketplace (No Sidebar, Exact Xiangongyun Layout) -->
    <template v-if="isFullWidthPage">
      <main v-if="loaded && !error">
        <PortalHome
          v-if="topSection === 'portal'"
          :overview="overview"
          :novels="novels"
          :cluster="cluster"
          @navigate="navigateSection($event)"
          @open-upload="openUpload"
        />
        <WorkflowMarket
          v-else
          :overview="overview"
          :novels="novels"
          :cluster="cluster"
          @navigate="navigateSection($event)"
        />
      </main>
      <main v-else style="padding: 24px;">
        <div class="panel startup-box" role="status">
          <p>{{ error || '正在连接镜序云台服务…' }}</p>
          <button v-if="error" class="btn btn-primary btn-sm" type="button" @click="loadCatalog">重新连接</button>
        </div>
      </main>
    </template>

    <!-- Two-Column Console Workspace (Floating Left Sidebar + Content Canvas) -->
    <div v-else class="cloud-body">
      <aside class="cloud-sidebar" aria-label="控制台菜单">
        <div class="side-group">
          <div class="side-group-title"><LayoutGrid :size="14" style="color: var(--accent);" /> 控制台</div>
          <a
            href="/console"
            class="side-item"
            :class="{ active: isTopRoute && topSection === 'console' }"
            @click="navigateSection('console', $event)"
          >
            <Layers3 :size="15" />
            <span>项目实例总览</span>
            <span v-if="novels.length" class="side-item-badge">{{ novels.length }}</span>
          </a>
          <a
            href="/cluster"
            class="side-item"
            :class="{ active: isTopRoute && topSection === 'cluster' }"
            @click="navigateSection('cluster', $event)"
          >
            <Server :size="15" />
            <span>GPU 容器实例</span>
            <span v-if="cluster" class="side-item-badge">{{ cluster.healthyCount }}/{{ cluster.configured }}</span>
          </a>
          <a
            href="/assets"
            class="side-item"
            :class="{ active: isTopRoute && topSection === 'assets' }"
            @click="navigateSection('assets', $event)"
          >
            <Volume2 :size="15" />
            <span>场景与声纹资产</span>
            <span v-if="overview" class="side-item-badge">{{ (overview.sceneCount || 0) + (overview.voiceRefCount || 0) }}</span>
          </a>
          <a
            href="/qa"
            class="side-item"
            :class="{ active: isTopRoute && topSection === 'qa' }"
            @click="navigateSection('qa', $event)"
          >
            <ShieldAlert :size="15" />
            <span>Critic 质检 / HITL</span>
          </a>
          <a
            href="/videos"
            class="side-item"
            :class="{ active: showVideosHome || (novel && activeTab === 'videos') }"
            @click="novel && ($event.preventDefault(), activeTab = 'videos')"
          >
            <Film :size="15" />
            <span>追剧看片馆</span>
          </a>
        </div>

        <div class="side-divider"></div>

        <div class="side-group">
          <div class="side-group-title muted"><Sparkles :size="14" /> 生产流水线</div>
          <a
            v-if="primaryNovel"
            :href="novelUrl(primaryNovel.id, 'chapters')"
            class="side-item"
            :class="{ active: novel && activeTab === 'chapters' && !showTasks }"
            @click="novel && ($event.preventDefault(), activeTab = 'chapters', showTasks = false)"
          >
            <BookOpen :size="15" />
            <span>分镜导演台</span>
          </a>
          <a
            v-if="primaryNovel"
            :href="novelUrl(primaryNovel.id, 'characters')"
            class="side-item"
            :class="{ active: novel && activeTab === 'characters' }"
            @click="novel && ($event.preventDefault(), activeTab = 'characters')"
          >
            <Users :size="15" />
            <span>角色设定卡</span>
            <span v-if="novel" class="side-item-badge">{{ characters.length }}</span>
          </a>
          <button
            v-if="novel"
            type="button"
            class="side-item"
            :class="{ active: showTasks }"
            @click="activeTab = 'chapters'; showTasks = !showTasks"
          >
            <Terminal :size="15" />
            <span>任务诊断日志</span>
          </button>
          <a
            v-if="primaryNovel?.clips?.[0]"
            :href="clipUrl(primaryNovel.id, primaryNovel.clips[0].id)"
            class="side-item"
          >
            <ScanLine :size="15" />
            <span>单镜返工影棚</span>
          </a>
        </div>

        <div class="side-divider"></div>

        <div class="side-group">
          <div class="side-group-title muted"><Database :size="14" /> 快捷入口</div>
          <a href="/market" class="side-item" @click="navigateSection('market', $event)">
            <Cpu :size="14" />
            <span>部署工作流广场</span>
          </a>
          <button type="button" class="side-item" @click="refreshCluster">
            <RotateCcw :size="14" :class="{ spin: clusterLoading }" />
            <span>{{ clusterLoading ? '探测算力中…' : '刷新节点心跳' }}</span>
          </button>
          <button v-if="isTopRoute" type="button" class="side-item" @click="openUpload">
            <Plus :size="15" />
            <span>导入小说原稿</span>
          </button>
        </div>
      </aside>

      <!-- Console Main Views -->
      <main v-if="loaded && !error && isTopRoute" class="cloud-main">
        <!-- Asset Center View -->
        <AssetCenter
          v-if="topSection === 'assets'"
          :overview="overview"
          :novels="novels"
          :loading="clusterLoading"
          @refresh="refreshCluster"
        />

        <!-- Multimodal Critic QC & HITL Center -->
        <QualityCenter
          v-else-if="topSection === 'qa'"
          :novels="novels"
        />

        <!-- Console Projects / GPU Cluster Views -->
        <template v-else>
          <section class="console-top-grid">
            <div class="panel action-card">
              <div class="action-card-row">
                <button class="btn btn-primary" type="button" @click="openUpload">
                  <Plus :size="15" /> 导入新小说项目
                </button>
                <a class="btn btn-outline" href="/market" @click="navigateSection('market', $event)">
                  <Layers3 :size="14" /> 工作流广场
                </a>
                <button class="btn btn-outline" type="button" @click="refreshCluster">
                  <RotateCcw :size="14" :class="{ spin: clusterLoading }" /> 探测 GPU 节点
                </button>

                <div v-if="topSection === 'console'" class="filter-bar">
                  <span class="filter-total">共 {{ filteredNovels.length }} 个项目</span>
                  <div class="filter-pills" role="tablist">
                    <button type="button" class="filter-pill" :class="{ active: projectFilter === 'all' }" @click="projectFilter = 'all'">全部</button>
                    <button type="button" class="filter-pill" :class="{ active: projectFilter === 'clips' }" @click="projectFilter = 'clips'">含返工片</button>
                    <button type="button" class="filter-pill" :class="{ active: projectFilter === 'chars' }" @click="projectFilter = 'chars'">已建角色</button>
                  </div>
                </div>
              </div>

              <div class="compliance-banner">
                <ShieldAlert :size="15" class="compliance-banner-icon" />
                <div>
                  <strong>管线运行规范：</strong>
                  当前默认启用 <b>MiniMax H3 8-Step Turbo LoRA</b> 与 <b>Z-Image-Turbo</b> 全自动补图及双图锁定（v5）；新场景与新角色自动生成参考底图，角色声纹严格复用演戏 WAV 母带。
                </div>
              </div>
            </div>

            <aside class="panel summary-card" aria-label="算力与生产概览">
              <div class="summary-card-head">
                <span class="summary-card-title">算力与生产概览</span>
                <span class="pill" :class="cluster?.healthyCount > 0 ? 'pill-green' : 'pill-amber'">
                  {{ cluster?.healthyCount > 0 ? '算力就绪' : '待机模式' }}
                </span>
              </div>
              <div class="summary-rows">
                <div class="summary-row">
                  <span>在线节点（占用 GPU）</span>
                  <strong>{{ cluster?.healthyCount ?? 0 }} / {{ cluster?.configured ?? 0 }} 台</strong>
                </div>
                <div class="summary-row">
                  <span>场景底图 / 声纹母带</span>
                  <strong>{{ overview?.sceneCount ?? 0 }} 图 / {{ overview?.voiceRefCount ?? 0 }} 音</strong>
                </div>
                <div class="summary-row">
                  <span>幂等缓存镜头</span>
                  <strong>{{ ledger?.readyEntries ?? 0 }} 镜</strong>
                </div>
              </div>
              <div class="summary-foot">
                <span>省算力命中 <b>{{ ledger?.totalCacheHits ?? 0 }} 次</b></span>
                <span>模式 <b>{{ videoMode === 'comfy' ? 'ComfyUI' : '本地演示' }}</b></span>
              </div>
            </aside>
          </section>

          <!-- View A: Novel Project Instances -->
          <template v-if="topSection === 'console'">
            <div class="console-section-head">
              <h2><Layers3 :size="16" style="color: var(--accent);" /> 小说影视工程实例</h2>
              <span>每个项目独立维护章节正文、角色设定卡、固定场景图与演戏声纹母带</span>
            </div>

            <div v-if="!filteredNovels.length" class="panel" style="padding: 40px; text-align: center; color: var(--muted);">
              <p style="font-size: 14px; font-weight: 600; color: var(--ink-strong);">当前筛选条件下暂无小说项目</p>
              <p style="font-size: 12.5px; margin-top: 6px;">可点击左上角「导入新小说项目」上传 TXT / Markdown / PDF 原稿。</p>
            </div>

            <div v-else class="instance-list">
              <article v-for="book in filteredNovels" :key="book.id" class="instance-card">
                <div class="instance-body">
                  <div class="inst-meta-col">
                    <div class="inst-meta-row">
                      <span class="inst-meta-label"><Hash :size="13" /> 项目名称</span>
                      <div class="inst-meta-val">
                        <a :href="novelUrl(book.id)" class="inst-title-link">{{ book.title }}</a>
                      </div>
                    </div>
                    <div class="inst-meta-row">
                      <span class="inst-meta-label"><FolderOpen :size="13" /> 项目 ID</span>
                      <div class="inst-meta-val mono">
                        <span>{{ book.id }}</span>
                        <button type="button" class="inst-copy-btn" :title="copiedId === book.id ? '已复制' : '复制项目 ID'" @click="copyText(book.id)">
                          <Check v-if="copiedId === book.id" :size="13" style="color: var(--success);" />
                          <Copy v-else :size="13" />
                        </button>
                      </div>
                    </div>
                    <div class="inst-meta-row">
                      <span class="inst-meta-label"><Cpu :size="13" /> 视频管线</span>
                      <div class="inst-meta-val">
                        <span class="spec-badge" :class="cluster?.healthyCount > 0 ? 'green' : ''">
                          <span class="spec-badge-tag" :class="cluster?.healthyCount > 0 ? 'green' : ''">
                            {{ cluster?.healthyCount > 0 ? '在线' : '待机' }}
                          </span>
                          <span class="spec-badge-val">{{ primaryGpuName }}</span>
                        </span>
                      </div>
                    </div>
                    <div class="inst-meta-row">
                      <span class="inst-meta-label"><HardDrive :size="13" /> 资产规模</span>
                      <div class="disk-bar">
                        <span class="disk-chip">{{ book.chapterCount || 0 }} 章节</span>
                        <span class="disk-chip">{{ book.characterCount || 0 }} 角色</span>
                        <span v-if="book.source" class="disk-chip">{{ sizeLabel(book.source.size) }}</span>
                      </div>
                    </div>
                  </div>

                  <div class="inst-mid-col">
                    <div class="inst-image-box">
                      <div class="inst-image-icon">
                        <img v-if="book.cover" :src="book.cover" alt="" />
                        <Sparkles v-else :size="18" />
                      </div>
                      <div style="min-width: 0;">
                        <div class="inst-image-title">
                          <CheckCircle2 :size="14" style="color: var(--success); flex-shrink: 0;" />
                          <span>H3_v5_AutoSceneLocked</span>
                        </div>
                        <div class="inst-image-sub">
                          分镜引擎：{{ storyModel || '规则起稿' }} · 自动补齐缺失场景与立绘
                        </div>
                      </div>
                    </div>

                    <div>
                      <div class="inst-gauges-head">
                        <span><Activity :size="12" style="color: var(--accent);" /> 管线与算力遥测</span>
                        <span style="color: var(--muted-2);">实时状态</span>
                      </div>
                      <div class="inst-gauges" style="margin-top: 8px;">
                        <RingGauge label="章节" :value="Math.min(100, (book.chapterCount || 0) > 0 ? 100 : 0)" :display="`${book.chapterCount || 0}章`" tone="blue" />
                        <RingGauge label="角色" :value="Math.min(100, (book.characterCount || 0) * 20)" :display="`${book.characterCount || 0}人`" tone="indigo" />
                        <RingGauge label="GPU" :value="gpuOnlinePct" :display="`${gpuOnlinePct}%`" tone="green" />
                        <RingGauge label="显存" :value="vramUsedPct" :display="`${vramUsedPct}%`" tone="lime" />
                      </div>
                    </div>
                  </div>

                  <div class="inst-services-col">
                    <div class="service-group">
                      <span class="service-group-label">核心生产服务</span>
                      <div class="service-chips">
                        <a class="service-chip" :href="novelUrl(book.id, 'chapters')">
                          <span class="service-chip-dot blue"><BookOpen :size="11" /></span>
                          分镜导演台
                        </a>
                        <a class="service-chip" :href="novelUrl(book.id, 'videos')">
                          <span class="service-chip-dot green"><Film :size="11" /></span>
                          追剧看片
                        </a>
                        <a class="service-chip" :href="novelUrl(book.id, 'characters')">
                          <span class="service-chip-dot purple"><Users :size="11" /></span>
                          角色资产
                        </a>
                      </div>
                    </div>

                    <div class="service-group">
                      <span class="service-group-label">返工与工具入口</span>
                      <div class="service-chips">
                        <a v-if="book.clips?.[0]" class="service-chip" :href="clipUrl(book.id, book.clips[0].id)">
                          <span class="service-chip-dot amber"><ScanLine :size="11" /></span>
                          单镜返工台
                        </a>
                        <a v-if="book.source?.url" class="service-chip" :href="book.source.url" download>
                          <span class="service-chip-dot blue"><ArrowDownToLine :size="11" /></span>
                          下载原稿
                        </a>
                        <button type="button" class="service-chip" @click="navigateSection('assets')">
                          <span class="service-chip-dot green"><Volume2 :size="11" /></span>
                          声纹/空镜
                        </button>
                      </div>
                    </div>
                  </div>
                </div>

                <footer class="instance-foot">
                  <span class="inst-status-badge" :class="cluster?.healthyCount > 0 ? 'online' : 'idle'">
                    <span class="status-dot" :class="cluster?.healthyCount > 0 ? 'online' : 'warn'"></span>
                    {{ cluster?.healthyCount > 0 ? '算力已连接' : '本地待机' }}
                  </span>

                  <span class="inst-foot-meta">
                    管线状态 <span class="pill pill-green" style="padding: 1px 7px;">v5 自动就绪</span>
                  </span>

                  <div class="inst-foot-actions">
                    <a class="btn btn-soft-green btn-sm btn-pill" :href="novelUrl(book.id, 'chapters')">
                      <Sparkles :size="13" /> 进入分镜生产
                    </a>
                    <a class="btn btn-outline btn-sm btn-pill" :href="novelUrl(book.id, 'videos')">
                      <Film :size="13" /> 成片连播
                    </a>
                    <a class="btn btn-outline btn-sm btn-pill" :href="novelUrl(book.id, 'characters')">
                      <Users :size="13" /> 设定卡
                    </a>
                  </div>

                  <div class="inst-foot-right">
                    <Clock :size="13" />
                    <span>默认 5s/镜 · 复用命中 <strong>{{ ledger?.totalCacheHits ?? 0 }}</strong> 次</span>
                  </div>
                </footer>
              </article>
            </div>
          </template>

          <!-- View B: GPU Container Cluster Nodes -->
          <template v-else>
            <div class="console-section-head">
              <h2><Server :size="16" style="color: var(--accent);" /> ComfyUI GPU 容器算力节点</h2>
              <span>支持单卡/多卡 SSH 隧道动态注册与最小负载路由</span>
            </div>

            <div v-if="!cluster?.nodes?.length" class="panel" style="padding: 36px 24px; text-align: center; color: var(--muted);">
              <Server :size="30" style="color: var(--muted-2); margin-bottom: 10px;" />
              <p style="font-size: 14.5px; font-weight: 700; color: var(--ink-strong);">当前未配置或未检测到云端 ComfyUI 节点</p>
              <p style="font-size: 12.5px; margin-top: 6px; max-width: 560px; margin-inline: auto; line-height: 1.7;">
                启动本地工作台时通过 <code class="mono">--comfy-url http://127.0.0.1:18188</code> 挂载云端 RTX 4090 D 隧道后，这里将实时显示显存占用、推理队列与节点心跳。
              </p>
              <div style="margin-top: 14px; display: flex; justify-content: center; gap: 10px;">
                <button type="button" class="btn btn-primary btn-sm" @click="refreshCluster">
                  <RotateCcw :size="13" :class="{ spin: clusterLoading }" /> 重新探测节点
                </button>
                <button type="button" class="btn btn-outline btn-sm" @click="navigateSection('console')">返回项目实例</button>
              </div>
            </div>

            <div v-else class="instance-list">
              <article v-for="(node, idx) in cluster.nodes" :key="node.url" class="instance-card">
                <div class="instance-body">
                  <div class="inst-meta-col">
                    <div class="inst-meta-row">
                      <span class="inst-meta-label"><Hash :size="13" /> 节点名称</span>
                      <div class="inst-meta-val">GPU-NODE-{{ String(idx + 1).padStart(2, '0') }}</div>
                    </div>
                    <div class="inst-meta-row">
                      <span class="inst-meta-label"><Terminal :size="13" /> 隧道地址</span>
                      <div class="inst-meta-val mono">
                        <span>{{ node.url }}</span>
                        <button type="button" class="inst-copy-btn" @click="copyText(node.url)">
                          <Check v-if="copiedId === node.url" :size="13" style="color: var(--success);" />
                          <Copy v-else :size="13" />
                        </button>
                      </div>
                    </div>
                    <div class="inst-meta-row">
                      <span class="inst-meta-label"><Cpu :size="13" /> GPU 规格</span>
                      <div class="inst-meta-val">
                        <span class="spec-badge" :class="node.healthy ? 'green' : ''">
                          <span class="spec-badge-tag" :class="node.healthy ? 'green' : ''">{{ node.healthy ? '在线' : '离线' }}</span>
                          <span class="spec-badge-val">{{ node.gpuName || 'RTX 4090 D × 1' }}</span>
                        </span>
                      </div>
                    </div>
                    <div class="inst-meta-row">
                      <span class="inst-meta-label"><HardDrive :size="13" /> 显存容量</span>
                      <div class="disk-bar">
                        <span class="disk-chip">空闲 {{ node.vramFreeGB ?? '—' }} GB</span>
                        <span class="disk-chip">总计 {{ node.vramTotalGB ?? '—' }} GB</span>
                      </div>
                    </div>
                  </div>

                  <div class="inst-mid-col">
                    <div class="inst-image-box">
                      <div class="inst-image-icon"><Server :size="18" /></div>
                      <div>
                        <div class="inst-image-title">
                          <CheckCircle2 v-if="node.healthy" :size="14" style="color: var(--success);" />
                          <span>ComfyUI_v0.45.1</span>
                        </div>
                        <div class="inst-image-sub">{{ node.healthy ? '已安装 MiniMax H3 + Z-Image-Turbo 节点' : (node.error || 'SSH 隧道未建立或远程实例已关机') }}</div>
                      </div>
                    </div>

                    <div class="inst-gauges">
                      <RingGauge label="显存" :value="nodeVramPct(node)" tone="blue" />
                      <RingGauge label="运行" :value="Math.min(100, (node.running || 0) * 50)" :display="`${node.running || 0}任务`" tone="green" />
                      <RingGauge label="排队" :value="Math.min(100, (node.pending || 0) * 25)" :display="`${node.pending || 0}排队`" tone="amber" />
                      <RingGauge label="缓存" :value="cacheHitPct" :display="`${ledger?.readyEntries ?? 0}镜`" tone="lime" />
                    </div>
                  </div>

                  <div class="inst-services-col">
                    <div class="service-group">
                      <span class="service-group-label">镜像服务入口</span>
                      <div class="service-chips">
                        <a v-if="node.healthy" class="service-chip" :href="node.url" target="_blank" rel="noopener">
                          <span class="service-chip-dot blue"><Sparkles :size="11" /></span>
                          打开 ComfyUI
                        </a>
                        <button type="button" class="service-chip" @click="refreshCluster">
                          <span class="service-chip-dot green"><RotateCcw :size="11" /></span>
                          探测心跳
                        </button>
                      </div>
                    </div>
                  </div>
                </div>

                <footer class="instance-foot">
                  <span class="inst-status-badge" :class="node.healthy ? 'online' : 'idle'">
                    <span class="status-dot" :class="node.healthy ? 'online' : 'warn'"></span>
                    {{ node.healthy ? '运行中' : '已离线' }}
                  </span>
                  <span class="inst-foot-meta">调度模式：{{ cluster.mode || 'single' }}</span>
                  <div class="inst-foot-right">
                    <span>路由权重：最小负载优先</span>
                  </div>
                </footer>
              </article>
            </div>
          </template>
        </template>
      </main>

      <!-- Novel Workspace View -->
      <main v-else-if="novel && !error" class="cloud-main">
        <section class="novel-subbar">
          <div class="novel-subbar-left">
            <div class="novel-thumb">
              <img v-if="novel.cover" :src="novel.cover" alt="" />
              <BookOpen v-else :size="20" />
            </div>
            <div>
              <h1>{{ novel.title }}</h1>
              <div class="novel-pills">
                <span class="pill mono">{{ novel.id }}</span>
                <span class="pill">{{ novel.chapterCount || 0 }} 章</span>
                <span class="pill pill-blue">{{ characters.length }} 个角色设定</span>
                <a v-if="novel.source" :href="novel.source.url" class="pill" style="text-decoration: none;" download>
                  <ArrowDownToLine :size="12" /> {{ typeLabel }} ({{ sizeLabel(novel.source.size) }})
                </a>
              </div>
            </div>
          </div>

          <div class="novel-subbar-right">
            <div class="seg-tabs" role="tablist">
              <button type="button" role="tab" class="seg-tab" :class="{ active: activeTab === 'chapters' }" @click="activeTab = 'chapters'">
                <BookOpen :size="14" /> 分镜导演台
              </button>
              <button type="button" role="tab" class="seg-tab" :class="{ active: activeTab === 'videos' }" @click="activeTab = 'videos'">
                <Film :size="14" /> 追剧看片
              </button>
              <button type="button" role="tab" class="seg-tab" :class="{ active: activeTab === 'characters' }" @click="activeTab = 'characters'">
                <Users :size="14" /> 角色设定卡 ({{ characters.length }})
              </button>
            </div>
            <button type="button" class="btn btn-outline btn-sm" @click="activeTab = 'chapters'; showTasks = !showTasks">
              <Activity :size="14" /> 诊断日志
            </button>
            <a v-if="novel.clips?.[0]" :href="clipUrl(novel.id, novel.clips[0].id)" class="btn btn-primary btn-sm">
              <ScanLine :size="14" /> 单镜返工
            </a>
          </div>
        </section>

        <Theater v-if="activeTab === 'videos'" :novel-id="novel.id" />
        <Chapters
          v-else-if="activeTab === 'chapters' && novel.source"
          :novel-id="novel.id"
          :characters="characters"
          :show-tasks="showTasks"
          @close-tasks="showTasks = false"
          @open-tasks="showTasks = true"
        />
        <div v-else-if="activeTab === 'chapters'" class="panel" style="padding: 28px; color: var(--muted); font-size: 13px;">
          该小说暂无关联原稿。
        </div>
        <Characters v-else :novel-id="novel.id" :characters="characters" @updated="refreshCharacters" />
      </main>

      <!-- Global Theater View -->
      <main v-else-if="showVideosHome" class="cloud-main">
        <Theater />
      </main>

      <!-- Loading / Error State -->
      <main v-else class="cloud-main">
        <div class="panel startup-box" role="status">
          <p>{{ error || '正在连接镜序云台服务…' }}</p>
          <a v-if="error && !isTopRoute" href="/console" class="btn btn-outline btn-sm"><ArrowLeft :size="14" /> 返回控制台</a>
          <button v-else-if="error" class="btn btn-primary btn-sm" type="button" @click="loadCatalog">重新连接</button>
        </div>
      </main>
    </div>

    <!-- Import Novel Modal -->
    <dialog v-if="isTopRoute" ref="uploadDialog" class="modal-dialog" @cancel="uploading && $event.preventDefault()">
      <form class="modal-form" @submit.prevent="upload">
        <div class="modal-head">
          <div>
            <h2>导入小说原稿</h2>
            <p>支持 TXT、Markdown 或 PDF，单个文件最大 25 MB。</p>
          </div>
          <button type="button" class="icon-btn" :disabled="uploading" aria-label="关闭" @click="closeUpload"><X :size="16" /></button>
        </div>
        <label class="modal-field">
          <span>原稿文件</span>
          <input type="file" accept=".txt,.md,.pdf" class="field-input" required :disabled="uploading" @change="selectFile" />
        </label>
        <label class="modal-field">
          <span>项目名称</span>
          <input v-model="title" type="text" class="field-input" maxlength="100" placeholder="默认使用文件名" :disabled="uploading" />
        </label>
        <p v-if="uploadError" style="color: var(--danger); font-size: 12.5px;" role="alert">{{ uploadError }}</p>
        <div class="modal-actions">
          <button type="button" class="btn btn-outline" :disabled="uploading" @click="closeUpload">取消</button>
          <button type="submit" class="btn btn-primary" :disabled="!file || uploading">{{ uploading ? '导入中…' : '创建项目' }}</button>
        </div>
      </form>
    </dialog>
  </div>
</template>

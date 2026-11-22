<script setup>
import { computed, onMounted, ref } from 'vue'
import {
  Activity, ArrowDownToLine, ArrowLeft, ArrowRight, BookOpen, ChevronRight,
  Film, Layers3, Plus, ScanLine, Sparkles, Users, X,
} from './icons.js'
import Workbench from './Workbench.vue'
import Chapters from './components/Chapters.vue'
import Characters from './components/Characters.vue'
import Theater from './components/Theater.vue'

const route = /^\/novels\/([a-z0-9]+)(?:\/(videos)|\/clips\/([a-z0-9-]+))?\/?$/.exec(window.location.pathname)
const novelId = route?.[1]
const isNovelVideos = route?.[2] === 'videos'
const clipId = route?.[3]
const showVideosHome = /^\/videos\/?$/.test(window.location.pathname)
const tabParam = new URLSearchParams(window.location.search).get('tab')
const initialTab = isNovelVideos || tabParam === 'videos' ? 'videos' : tabParam === 'characters' ? 'characters' : 'chapters'
const novelUrl = (id, tab) => `/novels/${id}${tab === 'videos' ? '/videos' : tab ? `?tab=${tab}` : ''}`
const clipUrl = (id, clip) => `/novels/${id}/clips/${clip}`
const apiPath = '/api' + (clipId ? clipUrl(novelId, clipId) : novelId ? `/novels/${novelId}` : '/novels')

const novels = ref([])
const novel = ref(null)
const characters = ref([])
const storyModel = ref('')
const videoMode = ref('demo')
const cluster = ref(null)
const clusterLoading = ref(false)
const activeTab = ref(initialTab)
const showTasks = ref(false)
const error = ref('')
const loaded = ref(false)
const uploading = ref(false)
const uploadError = ref('')
const uploadDialog = ref(null)
const file = ref(null)
const title = ref('')
const showHome = !novelId && window.location.pathname === '/'

const sizeLabel = size => size >= 1024 ** 2 ? (size / 1024 ** 2).toFixed(1) + ' MB' : Math.max(1, Math.round(size / 1024)) + ' KB'
const typeLabel = computed(() => novel.value?.source?.name.split('.').pop()?.toUpperCase())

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
    cluster.value = await readJson(await fetch('/api/cluster'))
  } catch {
    cluster.value = null
  } finally {
    clusterLoading.value = false
  }
}

async function loadCatalog() {
  error.value = ''
  try {
    if (clipId || showVideosHome) return
    if (!showHome && !novelId) throw new Error('找不到这个页面。')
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
  const form = uploadDialog.value.querySelector('form')
  form.reset()
  file.value = null
  title.value = ''
  uploadError.value = ''
  uploadDialog.value.showModal()
}

function closeUpload() {
  if (!uploading.value) uploadDialog.value.close()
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

onMounted(loadCatalog)
</script>

<template>
  <Workbench v-if="clipId" :api-path="apiPath" :novel-url="novelUrl(novelId)" />

  <div v-else class="shell">
    <header class="studio-bar">
      <div class="studio-bar-inner">
        <a href="/" class="brand-link" aria-label="镜序首页">
          <span class="brand-mark"><ScanLine :size="18" :stroke-width="2.4" /></span>
          镜序
        </a>
        <nav class="crumb" aria-label="当前位置">
          <a href="/">小说库</a>
          <template v-if="novel">
            <ChevronRight :size="14" />
            <span>{{ novel.title }}</span>
          </template>
        </nav>
        <div class="bar-actions">
          <button
            v-if="cluster"
            type="button"
            class="btn btn-dark btn-sm"
            :title="cluster.nodes?.map(n => `${n.url}: ${n.healthy ? `在线(${n.running}运行/${n.pending}排队)` : '离线'}`).join(' | ') || '点击刷新 GPU 集群状态'"
            @click="refreshCluster"
          >
            <Activity :size="13" :style="{ color: cluster.healthyCount > 0 ? '#5eead4' : '#f87171' }" />
            {{ clusterLoading ? '探测中…' : cluster.healthyCount > 0 ? `${cluster.healthyCount} 卡在线` : 'GPU 离线' }}
          </button>
          <template v-if="novel">
            <a href="/videos" class="btn btn-dark btn-sm">
              <Film :size="14" /> 追剧看片馆
            </a>
            <button type="button" class="btn btn-dark btn-sm" @click="activeTab = 'chapters'; showTasks = !showTasks">
              <Activity :size="14" /> 任务诊断日志
            </button>
            <a v-if="novel.clips[0]" :href="clipUrl(novel.id, novel.clips[0].id)" class="btn btn-primary btn-sm">
              <Film :size="14" /> 单镜返工台
            </a>
            <a href="/" class="btn btn-dark btn-sm">
              <ArrowLeft :size="14" /> 小说库
            </a>
          </template>
          <template v-else-if="showVideosHome">
            <a href="/" class="btn btn-dark btn-sm"><ArrowLeft :size="14" /> 返回小说库</a>
          </template>
          <template v-else-if="showHome">
            <a href="/videos" class="btn btn-dark btn-sm"><Film :size="14" /> 追剧看片馆</a>
            <button class="btn btn-primary btn-sm" type="button" @click="openUpload">
              <Plus :size="15" /> 导入小说
            </button>
          </template>
        </div>
      </div>
    </header>

    <main v-if="loaded && !error && showHome" class="page-wrap">
      <section class="home-hero">
        <div>
          <span class="home-hero-kicker"><Sparkles :size="13" /> AI 小说分镜与视频导演台</span>
          <h1>把小说章节拆成可拍摄的分镜与镜头</h1>
          <p class="home-hero-desc">自动按语义场景切分章节，结合角色设定卡与本地千问模型生成中文镜头提示词，支持原文高亮对照、底部字幕合成与暗夜影棚单镜返工。</p>
          <div class="home-steps">
            <span class="home-step"><b>01</b> 维护角色设定卡</span>
            <span class="home-step"><b>02</b> 左右对照生成镜头提示词</span>
            <span class="home-step"><b>03</b> 合成成片与单镜返工</span>
          </div>
          <div class="home-hero-actions">
            <a v-if="novels[0]" class="btn btn-primary" :href="novelUrl(novels[0].id)">
              <Sparkles :size="16" /> 进入《{{ novels[0].title }}》导演分镜台
            </a>
            <a class="btn btn-dark" href="/videos">
              <Film :size="16" /> 追剧看片馆
            </a>
            <button class="btn btn-dark" type="button" @click="openUpload">
              <Plus :size="16" /> 导入新小说
            </button>
          </div>
        </div>

        <div class="engine-card">
          <div class="engine-title">当前本地服务状态</div>
          <div class="engine-row">
            <span>分镜提示词模型</span>
            <span class="pill" :class="storyModel ? 'pill-dark-accent' : 'pill-dark'">{{ storyModel || '未启用（规则起稿）' }}</span>
          </div>
          <div class="engine-row">
            <span>视频生成管线</span>
            <span class="pill" :class="videoMode === 'comfy' ? 'pill-dark-accent' : 'pill-dark'">{{ videoMode === 'comfy' ? 'ComfyUI 已连接' : '本地演示模式' }}</span>
          </div>
          <div v-if="cluster" class="engine-row">
            <span>GPU 算力节点</span>
            <button type="button" class="pill" :class="cluster.healthyCount > 0 ? 'pill-dark-accent' : 'pill-dark'" style="border: 0; cursor: pointer;" @click="refreshCluster">
              {{ cluster.healthyCount > 0 ? `${cluster.healthyCount}/${cluster.configured} 卡在线（${cluster.mode}）` : '离线（点击刷新）' }}
            </button>
          </div>
          <div class="engine-row">
            <span>已导入小说</span>
            <strong>{{ novels.length }} 本</strong>
          </div>
        </div>
      </section>

      <div class="section-bar">
        <h2>我的小说项目</h2>
        <span>进入项目即可在左文右卡的导演分镜台生成提示词</span>
      </div>

      <div v-if="novels.length <= 2" class="bookshelf-feature">
        <article v-for="book in novels" :key="book.id" class="feature-book">
          <div class="feature-book-cover">
            <img v-if="book.cover" :src="book.cover" alt="" />
            <Layers3 v-else :size="40" />
            <span v-if="book.clips.length" class="book-badge"><Film :size="12" /> {{ book.clips.length }} 个片段可返工</span>
          </div>
          <div class="feature-book-body">
            <div>
              <h3>{{ book.title }}</h3>
              <div class="book-stats">
                <span class="pill">{{ book.chapterCount || 0 }} 个章节</span>
                <span class="pill pill-accent">{{ book.characterCount || 0 }} 个角色设定</span>
                <span v-if="book.source" class="pill">{{ book.source.name }}</span>
              </div>
            </div>
            <div class="feature-book-actions">
              <a class="btn btn-primary btn-sm" :href="novelUrl(book.id, 'chapters')">
                <Sparkles :size="14" /> 打开分镜导演台
              </a>
              <a class="btn btn-ghost btn-sm" :href="novelUrl(book.id, 'videos')">
                <Film :size="14" /> 追剧看片
              </a>
              <a class="btn btn-ghost btn-sm" :href="novelUrl(book.id, 'characters')">
                <Users :size="14" /> 角色设定卡
              </a>
              <a v-if="book.clips[0]" class="btn btn-ghost btn-sm" :href="clipUrl(book.id, book.clips[0].id)">
                <Film :size="14" /> 单镜返工工作台
              </a>
            </div>
          </div>
        </article>
      </div>

      <div v-else class="bookshelf">
        <a v-for="book in novels" :key="book.id" class="book-card" :href="novelUrl(book.id)">
          <div class="book-cover">
            <img v-if="book.cover" :src="book.cover" alt="" />
            <Layers3 v-else :size="36" />
            <span v-if="book.clips.length" class="book-badge"><Film :size="12" /> {{ book.clips.length }} 个片段可返工</span>
          </div>
          <div class="book-meta">
            <div>
              <h2>{{ book.title }}</h2>
              <div class="book-stats">
                <span class="pill">{{ book.chapterCount || 0 }} 章</span>
                <span class="pill">{{ book.characterCount || 0 }} 角色</span>
              </div>
            </div>
            <span class="book-go"><ArrowRight :size="17" /></span>
          </div>
        </a>
      </div>
    </main>

    <main v-else-if="novel && !error" class="page-wrap">
      <section class="novel-subbar">
        <div class="novel-subbar-left">
          <div class="novel-thumb">
            <img v-if="novel.cover" :src="novel.cover" alt="" />
            <BookOpen v-else :size="20" />
          </div>
          <div>
            <h1>{{ novel.title }}</h1>
            <div class="novel-pills">
              <span class="pill">{{ novel.chapterCount || 0 }} 章</span>
              <span class="pill pill-accent">{{ characters.length }} 个角色设定</span>
              <a v-if="novel.source" :href="novel.source.url" class="pill" style="text-decoration: none;" download>
                <ArrowDownToLine :size="12" /> {{ typeLabel }} ({{ sizeLabel(novel.source.size) }})
              </a>
            </div>
          </div>
        </div>

        <div class="novel-subbar-right">
          <div class="seg-tabs" role="tablist">
            <button type="button" role="tab" class="seg-tab" :class="{ active: activeTab === 'chapters' }" @click="activeTab = 'chapters'">
              <BookOpen :size="15" /> 分镜导演台
            </button>
            <button type="button" role="tab" class="seg-tab" :class="{ active: activeTab === 'videos' }" @click="activeTab = 'videos'">
              <Film :size="15" /> 追剧看片
            </button>
            <button type="button" role="tab" class="seg-tab" :class="{ active: activeTab === 'characters' }" @click="activeTab = 'characters'">
              <Users :size="15" /> 角色设定卡 ({{ characters.length }})
            </button>
          </div>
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

    <main v-else-if="showVideosHome" class="page-wrap">
      <Theater />
    </main>

    <main v-else class="page-wrap">
      <div class="startup-box" role="status">
        <p>{{ error || '正在载入工作台…' }}</p>
        <a v-if="error && !showHome" href="/" class="btn btn-ghost btn-sm"><ArrowLeft :size="14" /> 返回小说库</a>
        <button v-else-if="error" class="btn btn-primary btn-sm" type="button" @click="loadCatalog">重新连接</button>
      </div>
    </main>

    <dialog v-if="showHome" ref="uploadDialog" class="modal-dialog" @cancel="uploading && $event.preventDefault()">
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
          <span>小说名称</span>
          <input v-model="title" type="text" class="field-input" maxlength="100" placeholder="默认使用文件名" :disabled="uploading" />
        </label>
        <p v-if="uploadError" style="color: var(--danger); font-size: 13px;" role="alert">{{ uploadError }}</p>
        <div class="modal-actions">
          <button type="button" class="btn btn-ghost" :disabled="uploading" @click="closeUpload">取消</button>
          <button type="submit" class="btn btn-primary" :disabled="!file || uploading">{{ uploading ? '导入中…' : '保存原稿' }}</button>
        </div>
      </form>
    </dialog>
  </div>
</template>

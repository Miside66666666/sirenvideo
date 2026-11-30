<script setup>
import { ref } from 'vue'
import { ImagePlus, Pencil, Plus, Trash2, Users, X } from '../icons.js'

const props = defineProps({
  novelId: { type: String, required: true },
  characters: { type: Array, default: () => [] },
})
const emit = defineEmits(['updated'])

const base = `/api/novels/${props.novelId}/characters`
const dialog = ref(null)
const formName = ref('')
const formAppearance = ref('')
const editingId = ref('')
const editName = ref('')
const editAppearance = ref('')
const busy = ref(false)
const error = ref('')
const uploadingId = ref('')
const fileInput = ref(null)
const uploadTargetId = ref('')

async function readJson(response) {
  const data = await response.json()
  if (!response.ok) throw new Error(data.error || '操作失败，请重试。')
  return data
}

function openCreate() {
  formName.value = ''
  formAppearance.value = ''
  error.value = ''
  dialog.value?.showModal()
}

function closeCreate() {
  if (!busy.value) dialog.value?.close()
}

async function createCharacter() {
  if (busy.value) return
  busy.value = true
  error.value = ''
  try {
    await readJson(await fetch(base, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ name: formName.value, appearance: formAppearance.value }),
    }))
    dialog.value?.close()
    emit('updated')
  } catch (err) {
    error.value = err.message
  } finally {
    busy.value = false
  }
}

function startEdit(item) {
  editingId.value = item.id
  editName.value = item.name
  editAppearance.value = item.appearance
  error.value = ''
}

async function saveEdit(charId) {
  if (busy.value) return
  busy.value = true
  error.value = ''
  try {
    await readJson(await fetch(`${base}/${charId}`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ name: editName.value, appearance: editAppearance.value }),
    }))
    editingId.value = ''
    emit('updated')
  } catch (err) {
    error.value = err.message
  } finally {
    busy.value = false
  }
}

async function removeCharacter(item) {
  if (busy.value || !window.confirm(`确定删除角色「${item.name}」及其参考图吗？`)) return
  busy.value = true
  error.value = ''
  try {
    await readJson(await fetch(`${base}/${item.id}`, { method: 'DELETE' }))
    if (editingId.value === item.id) editingId.value = ''
    emit('updated')
  } catch (err) {
    error.value = err.message
  } finally {
    busy.value = false
  }
}

function triggerUpload(charId) {
  uploadTargetId.value = charId
  fileInput.value?.click()
}

async function uploadImage(event) {
  const file = event.target.files?.[0]
  event.target.value = ''
  const charId = uploadTargetId.value
  if (!file || !charId || busy.value) return
  if (!/\.(png|jpe?g|webp)$/i.test(file.name) || file.size <= 0 || file.size > 10 * 1024 * 1024) {
    error.value = '请选择 10 MB 以内的 PNG、JPG 或 WebP 参考图。'
    return
  }
  uploadingId.value = charId
  busy.value = true
  error.value = ''
  try {
    await readJson(await fetch(`${base}/${charId}/image`, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/octet-stream',
        'X-File-Name': encodeURIComponent(file.name),
      },
      body: file,
    }))
    emit('updated')
  } catch (err) {
    error.value = err.message
  } finally {
    uploadingId.value = ''
    busy.value = false
  }
}
</script>

<template>
  <section class="chars-wrap">
    <header class="chars-head">
      <div>
        <h2>角色设定卡与参考图</h2>
        <p>分镜起稿会自动保持外貌一致；镜头采用「独立起镜」并选定角色时，生成视频会上传其参考图作为首帧。</p>
      </div>
      <button type="button" class="btn btn-primary" :disabled="busy" @click="openCreate">
        <Plus :size="16" /> 添加角色
      </button>
    </header>

    <div v-if="error" class="alert alert-error" role="alert" style="margin-bottom: 16px;">
      <span>{{ error }}</span>
      <button type="button" aria-label="关闭" @click="error = ''"><X :size="15" /></button>
    </div>

    <input ref="fileInput" type="file" accept=".png,.jpg,.jpeg,.webp,image/png,image/jpeg,image/webp" hidden @change="uploadImage" />

    <div v-if="!characters.length" class="char-empty">
      <Users :size="30" />
      <p>还没有角色设定卡。添加主要人物的外貌与参考图后，模型生成的提示词会更稳定。</p>
      <button type="button" class="btn btn-primary" @click="openCreate"><Plus :size="16" /> 添加第一个角色</button>
    </div>

    <div v-else class="chars-grid">
      <article v-for="item in characters" :key="item.id" class="char-card">
        <div class="char-portrait">
          <img v-if="item.imageUrl" :src="item.imageUrl" :alt="item.name" />
          <Users v-else :size="34" />
          <button type="button" class="char-upload-btn" :disabled="busy" @click="triggerUpload(item.id)">
            <ImagePlus :size="14" />
            {{ uploadingId === item.id ? '上传中…' : item.imageUrl ? '更换参考图' : '上传参考图' }}
          </button>
        </div>

        <div v-if="editingId === item.id" class="char-body">
          <input v-model="editName" type="text" class="field-input" maxlength="40" placeholder="角色姓名" :disabled="busy" />
          <textarea v-model="editAppearance" rows="3" class="field-textarea" maxlength="400" placeholder="外貌、年龄、服装与标志特征" :disabled="busy" />
          <div class="char-actions">
            <button type="button" class="btn btn-primary btn-sm" :disabled="busy" @click="saveEdit(item.id)">保存</button>
            <button type="button" class="btn btn-ghost btn-sm" :disabled="busy" @click="editingId = ''">取消</button>
          </div>
        </div>

        <div v-else class="char-body">
          <div class="char-name-row">
            <h3>{{ item.name }}</h3>
            <div style="display: flex; gap: 5px; flex-wrap: wrap;">
              <span class="pill" :class="{ 'pill-blue': item.imageUrl }">{{ item.imageUrl ? '已有参考图' : '纯文字设定' }}</span>
              <span v-if="item.hasVoiceRef" class="pill pill-green">已锁声纹</span>
            </div>
          </div>
          <p class="char-desc">{{ item.appearance }}</p>
          <audio v-if="item.voiceRefUrl" :src="item.voiceRefUrl" controls preload="none" style="width: 100%; height: 32px; margin-bottom: 4px;" />
          <div class="char-actions">
            <button type="button" class="btn btn-ghost btn-sm" :disabled="busy" @click="startEdit(item)"><Pencil :size="13" /> 编辑</button>
            <button type="button" class="btn btn-danger btn-sm" style="margin-left: auto;" :disabled="busy" @click="removeCharacter(item)"><Trash2 :size="13" /> 删除</button>
          </div>
        </div>
      </article>
    </div>

    <dialog ref="dialog" class="modal-dialog" @cancel="busy && $event.preventDefault()">
      <form class="modal-form" @submit.prevent="createCharacter">
        <div class="modal-head">
          <div>
            <h2>添加角色设定</h2>
            <p>创建后可继续上传角色参考图。</p>
          </div>
          <button type="button" class="icon-btn" :disabled="busy" aria-label="关闭" @click="closeCreate"><X :size="16" /></button>
        </div>
        <label class="modal-field">
          <span>角色名称</span>
          <input v-model="formName" type="text" class="field-input" maxlength="40" required placeholder="例如：林枫" :disabled="busy" />
        </label>
        <label class="modal-field">
          <span>外貌与服装描述</span>
          <textarea v-model="formAppearance" rows="3" class="field-textarea" maxlength="400" required placeholder="例如：年轻东亚男性，黑发、金丝眼镜、深色现代西装。" :disabled="busy" />
        </label>
        <div class="modal-actions">
          <button type="button" class="btn btn-ghost" :disabled="busy" @click="closeCreate">取消</button>
          <button type="submit" class="btn btn-primary" :disabled="busy || !formName.trim() || !formAppearance.trim()">
            {{ busy ? '保存中…' : '保存角色' }}
          </button>
        </div>
      </form>
    </dialog>
  </section>
</template>

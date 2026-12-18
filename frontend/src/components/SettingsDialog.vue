<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { getMemorySettings, getUserProfile, saveUserProfile, updateMemorySettings,
  type MemorySettings, type UserProfile } from '../api/chat'
import AppIcon from './AppIcon.vue'
import MarkdownRenderer from './MarkdownRenderer.vue'

defineEmits<{ close: [] }>()
const modal = ref<HTMLDialogElement>()
const settings = ref<MemorySettings>()
const profile = ref<UserProfile>()
const editing = ref(false)
const draft = ref('')
const busy = ref(false)
const loading = ref(true)
const error = ref('')
const status = ref('')
const switches = [
  { key: 'global_memory', label: '全局记忆', hint: '在所有项目中使用用户画像，允许助手更新长期偏好。' },
  { key: 'cross_project_search', label: '跨项目记忆检索', hint: '允许助手按需搜索和读取其他项目的记忆。' },
] as const

const bytes = (s: string) => new TextEncoder().encode(s).length
const size = computed(() => bytes(editing.value ? draft.value : profile.value?.content ?? ''))
const dirty = computed(() => editing.value && draft.value !== profile.value?.content)
const over = computed(() => size.value > 8192 && size.value >= bytes(profile.value?.content ?? ''))

async function perform(action: () => Promise<void>) {
  if (busy.value) return
  busy.value = true
  error.value = status.value = ''
  try {
    await action()
  } catch (e) {
    error.value = e instanceof Error ? e.message : '无法更新记忆设置'
  } finally {
    busy.value = loading.value = false
  }
}

function reload() {
  if (dirty.value && !window.confirm('重新读取会丢弃未保存的编辑，继续吗？')) return
  void perform(async () => {
    settings.value = await getMemorySettings()
    profile.value = await getUserProfile()
    editing.value = false
  })
}

function toggle(key: keyof MemorySettings) {
  void perform(async () => {
    settings.value = await updateMemorySettings({ [key]: !settings.value![key] })
    status.value = '已保存，下轮生效'
  })
}

function edit() {
  draft.value = profile.value!.content
  error.value = status.value = ''
  editing.value = true
}

function save() {
  if (!draft.value.trim() && !window.confirm('清空用户画像？已有对话中的历史内容会保留。')) return
  void perform(async () => {
    profile.value = await saveUserProfile({ content: draft.value, revision: profile.value!.revision })
    editing.value = false
    status.value = '用户画像已保存'
  })
}

function close() {
  if (busy.value && !loading.value) return
  if (!dirty.value || window.confirm('放弃未保存的编辑并关闭设置？')) modal.value?.close()
}

onMounted(() => {
  modal.value?.showModal()
  reload()
})
</script>

<template>
  <dialog ref="modal" aria-labelledby="settings-title" @cancel.prevent="close" @keydown.esc.stop @close="$emit('close')">
    <div class="layout">
      <aside>
        <h2 id="settings-title">设置</h2>
        <div class="selected" aria-current="page"><AppIcon name="book" />记忆</div>
      </aside>
      <section aria-label="记忆设置">
        <header>
          <h3>记忆设置</h3>
          <button :disabled="busy" aria-label="重新读取" title="重新读取" @click="reload"><AppIcon name="refresh" /></button>
          <button aria-label="关闭设置" :disabled="busy && !loading" @click="close"><AppIcon name="close" /></button>
        </header>
        <p v-if="loading">正在读取设置…</p>
        <template v-if="settings">
          <div v-for="item in switches" :key="item.key" class="row">
            <div><strong>{{ item.label }}</strong><p :id="item.key">{{ item.hint }}</p></div>
            <button role="switch" :aria-label="item.label" :aria-describedby="item.key"
              :aria-checked="settings[item.key]" :disabled="busy" @click="toggle(item.key)" />
          </div>
          <p class="note">开关从下一轮生效。关闭后，已有对话中加载过的内容仍会保留。</p>
        </template>
        <template v-if="profile">
          <div class="heading">
            <strong>用户画像</strong><span>USER.md</span>
            <button v-if="!editing" class="edit" :disabled="busy" @click="edit"><AppIcon name="edit" />编辑</button>
          </div>
          <textarea v-if="editing" v-model="draft" aria-label="用户画像内容" :disabled="busy" spellcheck="false"
            placeholder="用 Markdown 记录你的背景、编码习惯或沟通偏好。" />
          <div v-else class="preview">
            <MarkdownRenderer v-if="profile.content.trim()" :text="profile.content" :streaming="false" />
            <div v-else class="empty">
              <AppIcon name="user" />
              <strong>尚未填写用户画像</strong>
              <p>可以在这里编辑，或启用全局记忆后告诉助手你的偏好。</p>
            </div>
          </div>
          <footer>
            <div class="meter" :class="{ warn: size >= 6144, over }">
              <progress aria-label="画像容量" :value="size" max="8192" />
              {{ (size / 1024).toFixed(2) }} / 8 KiB
            </div>
            <template v-if="editing">
              <button :disabled="busy" @click="editing = false; error = ''">取消</button>
              <button class="primary" :disabled="busy || !dirty || over" @click="save">保存</button>
            </template>
          </footer>
          <p v-if="size >= 6144" class="warn">{{ size > 8192 ? '画像超出 8 KiB，请精简。' : '已达到 6 KiB，建议合并重复的偏好。' }}</p>
        </template>
        <p v-if="error" role="alert">{{ error }} <button :disabled="busy" @click="reload">重新读取</button></p>
        <p v-else role="status">{{ status }}</p>
      </section>
    </div>
  </dialog>
</template>

<style scoped>
dialog { padding: 0; border: 1px solid #e4e9f1; border-radius: 18px; width: min(750px, 94vw); max-width: none;
  max-height: 91dvh; color: #1d293b; box-shadow: 0 24px 90px #14233e30; font-size: 14px; }
dialog::backdrop { background: #15254548; }
.layout { display: grid; grid-template-columns: 160px minmax(0, 1fr); }
aside { padding: 26px 12px; background: #f8f9fb; border-right: 1px solid #edf0f5; }
section { padding: 22px 28px 14px; min-width: 0; }
h2, h3 { font-size: 18px; margin: 0; }
h2 { margin: 0 10px 22px; }
header, .heading, footer, .row, .selected, .meter, button { display: flex; align-items: center; gap: 8px; }
.selected { padding: 10px 12px; border-radius: 9px; color: #235bd7; background: #e9f1ff; font-weight: 600; }
h3, .row div, .meter { flex: 1; }
.icon { width: 17px; height: 17px; }
button { cursor: pointer; border: 0; border-radius: 7px; padding: 7px; background: transparent; font: inherit; color: #53637b; }
button:hover { background: #f0f3f8; }
button:disabled { opacity: .5; cursor: default; }
:focus-visible { outline: 2px solid #3370ff; outline-offset: 2px; }
.row { padding: 17px 0; border-bottom: 1px solid #edf0f5; }
p, span, .meter { font-size: 12px; color: #64748b; line-height: 1.6; margin: 4px 0 0; }
[role=switch] { width: 38px; height: 22px; border-radius: 16px; padding: 3px; background: #bcc6d5; }
[role=switch]::before { content: ''; display: block; width: 16px; height: 16px; border-radius: 50%; background: white; transition: transform .15s; }
[aria-checked=true], .primary { background: #326af6; color: white; }
[aria-checked=true]::before { transform: translateX(16px); }
.primary { padding-inline: 16px; }
.primary:hover { background: #2158d8; }
.note { margin-top: 10px; }
.heading { min-height: 34px; margin: 18px 0 8px; }
.edit { margin-left: auto; font-size: 13px; color: #235bd7; }
span { margin: 0; font-family: monospace; }
.preview, textarea { display: block; width: 100%; height: clamp(160px, 28dvh, 310px); border-radius: 10px;
  border: 1px solid #e1e7f0; overflow: auto; font-size: 14px; line-height: 1.65; padding: 14px; }
.preview { background: #fbfcfe; }
.preview :deep(.markdown > :first-child) { margin-top: 0; }
textarea { resize: vertical; font-family: Consolas, monospace; color: inherit; line-height: 1.65; }
.empty { min-height: 100%; text-align: center; display: grid; place-content: center; justify-items: center; }
.empty .icon { width: 26px; height: 26px; color: #8193ac; margin-bottom: 10px; }
footer { margin-top: 10px; min-height: 34px; }
.meter { margin: 0; }
progress { width: min(80px, 12vw); height: 6px; accent-color: #326af6; }
.warn { color: #955300; }
.over, [role=alert] { color: #b42318; }
[role=alert] button { display: inline; color: #235bd7; }
[role=status] { color: #107451; min-height: 19px; }
@media (max-width: 640px) {
  .layout { display: block; }
  aside { display: none; }
  section { padding: 16px; }
  .row { padding: 12px 0; gap: 15px; }
  .meter { flex-wrap: wrap; gap: 3px; }
}
</style>

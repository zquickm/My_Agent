<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { projectMemory, type MemoryEntry, type MemoryDetail, type ProjectInfo } from '../api/chat'
import AppIcon from './AppIcon.vue'

const props = defineProps<{ project: ProjectInfo }>()
defineEmits<{ close: [] }>()
const api = projectMemory(props.project.id)
const labels = { user: '用户背景', feedback: '使用反馈', project: '项目决策', reference: '参考资料' }
const modal = ref<HTMLDialogElement>()
const entries = ref<MemoryEntry[]>([])
const detail = ref<MemoryDetail>()
const query = ref('')
const busy = ref(false)
const error = ref('')
const matches = computed(() => entries.value.filter(entry =>
  [entry.title, entry.description, entry.name, labels[entry.type]].join(' ').toLowerCase()
    .includes(query.value.trim().toLowerCase())))

async function perform(action: () => Promise<void>) {
  if (busy.value) return
  busy.value = true
  error.value = ''
  try {
    await action()
  } catch (e) {
    error.value = e instanceof Error ? e.message : '无法读取项目记忆'
  } finally {
    busy.value = false
  }
}

async function refresh() {
  entries.value = await api.list()
}

function save() {
  const item = detail.value
  if (!item) return
  void perform(async () => {
    const { title, type, description, content } = item
    await api.edit(item, { title, type, description, content })
    detail.value = undefined
    await refresh()
  })
}

function remove(entry: MemoryEntry) {
  if (!window.confirm('从本项目删除「' + entry.title + '」？已有的聊天记录仍会保留。')) return
  void perform(async () => {
    await api.remove(entry)
    await refresh()
  })
}

function back() {
  detail.value = undefined
  error.value = ''
  void perform(refresh)
}

onMounted(() => {
  modal.value?.showModal()
  void perform(refresh)
})
</script>

<template>
  <dialog ref="modal" aria-labelledby="memory-title" @close="$emit('close')" @keydown.esc.stop>
    <header>
      <div>
        <h2 id="memory-title">{{ detail ? '编辑记忆' : '项目记忆' }}</h2>
        <p :title="project.path">{{ project.name }} · 同一项目下的对话共享，从下一轮生效</p>
      </div>
      <button aria-label="关闭" @click="modal?.close()">✕</button>
    </header>
    <p v-if="error" role="alert">{{ error }}</p>
    <form v-if="detail" @submit.prevent="save">
      <fieldset :disabled="busy">
        <p v-if="detail.needs_review">来源对话已改写，助手暂不使用这条记忆。核对并保存后恢复。</p>
        <div class="pair">
          <label>标题<input v-model.trim="detail.title" required maxlength="80"></label>
          <label>类别<select v-model="detail.type">
            <option v-for="(label, key) in labels" :key="key" :value="key">{{ label }}</option>
          </select></label>
        </div>
        <label>索引简介<input v-model.trim="detail.description" required maxlength="240"></label>
        <label>记忆正文<textarea v-model="detail.content" required maxlength="3000" rows="10" /></label>
        <footer>
          <span>{{ detail.name }}.md</span>
          <button type="button" @click="back">返回列表</button>
          <button class="primary" type="submit" :disabled="!detail.content.trim()">保存修改</button>
        </footer>
      </fieldset>
    </form>
    <template v-else>
      <div class="bar">
        <input v-model="query" placeholder="搜索标题、简介或类别" aria-label="搜索项目记忆" type="search">
        <button :disabled="busy" title="刷新" aria-label="刷新" @click="perform(refresh)"><AppIcon name="refresh" /></button>
      </div>
      <div class="list" :aria-busy="busy">
        <p v-if="!matches.length && !error" class="empty">
          {{ busy ? '正在读取…' : entries.length ? '没有匹配的记忆' : '暂无项目记忆。可以在对话中告诉助手“请为这个项目记住…”' }}
        </p>
        <article v-for="entry in matches" :key="entry.name">
          <button class="entry" :disabled="busy" @click="perform(async () => { detail = await api.read(entry.name) })">
            <span v-if="entry.needs_review" class="review">待复核 · 暂停使用</span>
            <span v-else>{{ labels[entry.type] }} · {{ new Date(entry.updated_at).toLocaleDateString() }}</span>
            <strong>{{ entry.title }}</strong>
            <p>{{ entry.description }}</p>
          </button>
          <button :disabled="busy" :aria-pressed="entry.pinned" :title="entry.pinned ? '取消置顶' : '置顶'"
            :aria-label="(entry.pinned ? '取消置顶' : '置顶') + entry.title"
            @click="perform(async () => { await api.edit(entry, { pinned: !entry.pinned }); await refresh() })">
            <AppIcon name="pin" />
          </button>
          <button class="delete" :disabled="busy" title="删除" :aria-label="'删除' + entry.title" @click="remove(entry)">
            <AppIcon name="trash" />
          </button>
        </article>
      </div>
      <footer><span>共 {{ entries.length }} 条 · 点击记忆查看和编辑</span></footer>
    </template>
  </dialog>
</template>

<style scoped>
dialog { width: min(580px, 94vw); max-height: 88dvh; border: 1px solid #e6ebf3; border-radius: 16px; padding: 22px;
  color: #1d293b; box-shadow: 0 18px 70px #13275028; font-size: 14px; }
dialog::backdrop { background: #15254540; }
header, article, .bar, footer, .pair { display: flex; align-items: center; gap: 8px; }
header { justify-content: space-between; margin-bottom: 18px; }
h2, p { margin: 0; overflow-wrap: anywhere; }
h2 { font-size: 18px; }
p, span { color: #67748a; font-size: 12px; line-height: 1.6; }
p { margin-top: 4px; }
[role=alert] { color: #b42318; margin-bottom: 12px; }
.review { color: #915200; }
button { padding: 8px; background: transparent; border: none; border-radius: 7px; cursor: pointer; font: inherit; color: #526077; }
button:hover, [aria-pressed=true] { background: #eef4ff; color: #235bd7; }
button:disabled { opacity: .55; cursor: default; }
.delete:hover { color: #b42318; background: #fff1f1; }
.icon { width: 16px; height: 16px; }
.list { max-height: 52dvh; overflow-y: auto; margin-top: 10px; }
article { border-bottom: 1px solid #edf0f6; gap: 2px; padding: 5px 0; }
.entry { flex: 1; min-width: 0; text-align: left; overflow-wrap: anywhere; }
strong { display: block; color: #26354c; margin-top: 2px; }
.empty { padding: 56px 12px; text-align: center; }
fieldset { padding: 0; margin: 0; min-width: 0; border: none; display: grid; gap: 12px; }
label { display: grid; gap: 6px; color: #43516b; font-size: 13px; min-width: 0; }
.pair label:first-child { flex: 1; }
input, textarea, select { font: inherit; color: #1d293b; border-radius: 8px; border: 1px solid #dce2eb;
  width: 100%; min-width: 0; padding: 9px; background: #fff; }
textarea { resize: vertical; line-height: 1.65; }
:focus-visible { outline: 2px solid #3370ff; outline-offset: -2px; }
footer { margin-top: 14px; }
footer span { flex: 1; min-width: 0; overflow-wrap: anywhere; }
.primary { background: #326af6; color: white; padding-inline: 16px; }
.primary:hover { background: #2158d8; color: white; }
</style>

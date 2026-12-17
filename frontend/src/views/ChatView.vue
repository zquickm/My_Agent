<script setup lang="ts">
import { ref, computed, onMounted, nextTick, watch } from 'vue'
import { useChatStore, type ChatNode } from '../stores/chat'
import ContextIndicator from '../components/ContextIndicator.vue'
import ModelPicker from '../components/ModelPicker.vue'
import MarkdownRenderer from '../components/MarkdownRenderer.vue'
import AppIcon from '../components/AppIcon.vue'
import ActivityLog from '../components/ActivityLog.vue'
import { fetchSkills, type SkillInfo } from '../api/chat'

const store = useChatStore()
const input = computed({ get: () => store.draft.text, set: text => { store.draft.text = text } })
const inputEl = ref<HTMLInputElement | null>(null)
const threadEl = ref<HTMLElement | null>(null)
const editing = ref<ChatNode>()
const editText = ref('')

// 编辑草稿独立于底部输入框，取消时不触碰会话记录。
async function startEdit(node: ChatNode) {
  editing.value = node
  editText.value = node.text
  await nextTick()
  const field = threadEl.value?.querySelector('textarea')
  field?.focus()
  field?.setSelectionRange(field.value.length, field.value.length)
}

watch(() => [store.sessionId, store.nodes, store.activeRunId], () => {
  editing.value = undefined
})

function regenerate(index: number) {
  const user = store.nodes[index - 1]
  if (user?.role !== 'user') return
  if (index < store.nodes.length - 1 &&
      !window.confirm('重新生成会移除这条回答和之后的对话。已执行的操作不会撤销，工具可能再次运行。继续吗？')) return
  void store.rewrite(user)
}

const skills = ref<SkillInfo[]>([])
const selectedSkill = computed({ get: () => store.draft.skill, set: skill => { store.draft.skill = skill } })
const skillStatus = ref('')
const inputFocused = ref(false)
const skillButtonOpen = ref(false)
const skillMenuDismissed = ref(false)
const activeSkillIndex = ref(0)

const skillQuery = computed(() => {
  if (skillButtonOpen.value) return ''
  // 选定技能后，输入框里只编辑任务正文。
  if (selectedSkill.value) return null
  return /^\/([A-Za-z0-9_-]{0,64})$/.exec(input.value)?.[1] ?? null
})

const skillMenuOpen = computed(
  () => inputFocused.value && !skillMenuDismissed.value &&
    !store.busy && skillQuery.value !== null,
)

const matchingSkills = computed(() => {
  const query = skillQuery.value?.toLowerCase() ?? ''
  return skills.value.filter(skill => skill.name.toLowerCase().startsWith(query))
})

const activeSkillId = computed(() =>
  skillMenuOpen.value && matchingSkills.value[activeSkillIndex.value]
    ? `skill-option-${activeSkillIndex.value}`
    : undefined,
)

// 每次打开菜单都获取当前版本，关闭时取消尚未结束的请求。
watch(skillMenuOpen, async (open, _previous, onCleanup) => {
  if (!open) return

  const controller = new AbortController()
  onCleanup(() => controller.abort())

  skills.value = []
  skillStatus.value = '正在加载技能…'

  try {
    const result = await fetchSkills(controller.signal)
    if (!controller.signal.aborted) {
      skills.value = result
      skillStatus.value = ''
    }
  } catch {
    if (!controller.signal.aborted) skillStatus.value = '暂时无法加载技能'
  }
})

/** 编辑前缀时重置选中项，并允许重新显示菜单。 */
function onComposerInput() {
  skillButtonOpen.value = false
  skillMenuDismissed.value = false
  activeSkillIndex.value = 0
}

/** 记录选中的技能，清空菜单查询，等待输入任务正文。 */
function pickSkill(skill: SkillInfo) {
  if (!skillButtonOpen.value) input.value = ''
  skillButtonOpen.value = false
  selectedSkill.value = skill.name
  inputEl.value?.focus()
}

/** 取消本轮的技能选择，并回到任务输入框。 */
function clearSkill() {
  selectedSkill.value = undefined
  inputEl.value?.focus()
}

/** 空输入时用退格清除技能，并处理技能菜单的键盘操作。 */
function onComposerKeydown(event: KeyboardEvent) {
  if (event.isComposing) return
  if (event.key === 'Backspace' && selectedSkill.value && !input.value) {
    event.preventDefault()
    clearSkill()
    return
  }
  if (!skillMenuOpen.value) return

  if (event.key === 'Escape') {
    event.preventDefault()
    skillButtonOpen.value = false
    skillMenuDismissed.value = true
    return
  }

  if (event.key === 'Enter') {
    event.preventDefault()
    const skill = matchingSkills.value[activeSkillIndex.value]
    if (skill) pickSkill(skill)
    return
  }

  const count = matchingSkills.value.length
  if (!count || (event.key !== 'ArrowDown' && event.key !== 'ArrowUp')) return

  event.preventDefault()
  const offset = event.key === 'ArrowDown' ? 1 : -1
  activeSkillIndex.value = (activeSkillIndex.value + offset + count) % count

  void nextTick(() => {
    if (activeSkillId.value) {
      document.getElementById(activeSkillId.value)?.scrollIntoView({ block: 'nearest' })
    }
  })
}

function openSkills() {
  const dismiss = skillMenuOpen.value
  skillButtonOpen.value = !dismiss && skillQuery.value === null
  skillMenuDismissed.value = dismiss
  activeSkillIndex.value = 0
  inputEl.value?.focus()
}

const title = computed(
  () => store.sessions.find((s) => s.session_id === store.sessionId)?.title || '新对话',
)

onMounted(() => {
  store.init()
  inputEl.value?.focus()
})

async function submit() {
  const text = input.value.trim()
  if (!text || store.busy || !store.currentModel) return
  skillButtonOpen.value = false
  const skill = selectedSkill.value
  await store.send(text, skill)
  await nextTick()
  inputEl.value?.focus()
}

let following = true
function trackScroll() {
  const el = threadEl.value
  if (el) following = el.scrollHeight - el.scrollTop - el.clientHeight < 72
}

watch(
  () => [store.sessionId, store.nodes.at(-1)?.lastSeq, store.nodes.length],
  async ([session, , size], previous) => {
    if (session !== previous[0] || size !== previous[2]) following = true
    if (!following) return
    await nextTick()
    threadEl.value?.scrollTo({ top: threadEl.value.scrollHeight })
  },
)
</script>

<template>
  <div class="chat" :class="{ empty: !store.nodes.length }">
    <div class="chat-top">
      <span class="title">{{ title }}</span>
      <span v-if="store.disconnected" class="connection" role="status">重新连接中…</span>
      <button v-if="store.activeRunId && store.current?.open" type="button" class="interrupt" :disabled="store.stopping"
        @click="store.stop">{{ store.stopping ? '正在中断…' : '中断任务' }}</button>
    </div>

    <div class="thread" ref="threadEl" @scroll.passive="trackScroll">
      <div v-if="store.nodes.length" :key="store.sessionId" class="thread-inner">
        <div v-for="(node, i) in store.nodes" :key="node.seq" class="bubble" :class="[node.role, { editing: editing === node }]">
          <form v-if="editing === node" class="edit-form" @submit.prevent="store.rewrite(node, editText)">
            <span v-if="node.skill" class="message-skill">/{{ node.skill }}</span>
            <textarea v-model="editText" aria-label="编辑消息" rows="3" :disabled="store.busy"
              @keydown.esc.stop="editing = undefined"></textarea>
            <small>发送后将替换本轮回答，移除后续对话。已执行的操作不会撤销。</small>
            <div class="edit-actions">
              <button type="button" :disabled="store.busy" @click="editing = undefined">取消</button>
              <button type="submit" :disabled="!store.canRewrite || !editText.trim()">发送</button>
            </div>
          </form>
          <template v-else-if="node.role === 'user'">
            <p><span v-if="node.skill" class="message-skill">/{{ node.skill }}</span>{{ node.skill && node.text ? ' ' : '' }}{{ node.text }}</p>
            <button v-if="store.canRewrite && !editing" type="button" class="message-action"
              title="编辑消息" aria-label="编辑消息" @click="startEdit(node)"><AppIcon name="edit" /></button>
          </template>
          <template v-else>
            <template v-for="(part, index) in node.parts" :key="part.seq">
              <ActivityLog v-if="part.kind === 'group'" :items="part.items" :session="store.sessionId" />
              <p v-else-if="part.kind === 'steer'" class="steer">{{ part.text }}</p>
              <MarkdownRenderer v-else :text="part.text" :streaming="!store.paused && !node.done && index === node.parts.length - 1" />
            </template>
            <p v-if="node.interrupted" class="interrupted">已中断</p>
            <button v-if="node.done && store.canRewrite && !editing && store.nodes[i - 1]?.role === 'user'"
              type="button" class="message-action" title="重新生成（工具可能再次运行）" aria-label="重新生成"
              @click="regenerate(i)"><AppIcon name="refresh" /></button>
            <div v-if="!store.paused && !node.done && node.parts.at(-1)?.kind !== 'text'" class="dots" role="status" aria-label="正在思考"><i></i><i></i><i></i></div>
          </template>
        </div>
      </div>

      <p v-if="store.error" class="error">出错了：{{ store.error }}</p>
    </div>

    <div class="composer-wrap">
      <div v-if="!store.nodes.length" class="hero">
        <svg viewBox="0 0 48 48" aria-hidden="true">
          <path d="M6 36V16Q6 8 12 14L24 30 36 14Q42 8 42 16V36" />
          <path d="M6 36 18 20M30 20 42 36" opacity=".38" />
        </svg>
        <h1>今天想做什么？</h1>
      </div>
      <div v-if="store.current?.queue.length" class="inbox" aria-label="待处理消息">
        <div v-for="item in store.current.queue" :key="item.id" class="queued">
          <span v-if="item.queue === 'step'" class="next-step">下一步</span>
          <span class="queued-text" :title="item.content">{{ item.skill ? '/' + item.skill + ' ' : '' }}{{ item.content }}</span>
          <button v-if="item.queue === 'turn' && store.current.open" type="button" title="插入当前任务" aria-label="插入当前任务"
            @click="store.control('steer', item.id)">
            <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M20 5v10H4m6-6-6 6 6 6"/></svg>
          </button>
          <button type="button" title="移除消息" aria-label="移除消息" @click="store.control('remove', item.id)">
            <svg viewBox="0 0 24 24" aria-hidden="true"><path d="m6 6 12 12M6 18 18 6"/></svg>
          </button>
        </div>
      </div>
      <form class="composer" @submit.prevent="submit">
        <div v-if="skillMenuOpen" class="skill-menu">
          <div v-if="!matchingSkills.length" class="skill-status" role="status">
            {{ skillStatus || '没有匹配的技能' }}
          </div>

          <ul id="skill-options" role="listbox" aria-label="可用技能">
            <li
              v-for="(skill, index) in matchingSkills"
              :id="`skill-option-${index}`"
              :key="skill.name"
              role="option"
              :aria-selected="index === activeSkillIndex"
              @pointerdown.prevent
              @pointerenter="activeSkillIndex = index"
              @click="pickSkill(skill)"
            >
              <span class="skill-name">/{{ skill.name }}</span>
              <span class="skill-version">{{ skill.version }}</span>
              <span class="skill-description">{{ skill.description }}</span>
            </li>
          </ul>
        </div>

        <div class="composer-input-row">
          <button
            v-if="selectedSkill"
            type="button"
            class="selected-skill"
            :aria-label="`移除技能 ${selectedSkill}`"
            :title="`移除技能 ${selectedSkill}`"
            :disabled="store.busy"
            @click="clearSkill"
          >
            /{{ selectedSkill }}
          </button>
          <input
            ref="inputEl"
            v-model="input"
            :disabled="store.busy"
            role="combobox"
            aria-label="发消息给 My_Agent"
            aria-autocomplete="list"
            :aria-expanded="skillMenuOpen"
            :aria-controls="skillMenuOpen ? 'skill-options' : undefined"
            :aria-activedescendant="activeSkillId"
            :placeholder="selectedSkill ? undefined : store.activeRunId || store.paused ? '输入补充指令或下一个任务' : '输入你的问题，或按 / 选择技能'"
            @focus="inputFocused = true"
            @blur="inputFocused = false; skillButtonOpen = false"
            @input="onComposerInput"
            @keydown="onComposerKeydown"
          />
        </div>
        <div class="composer-row">
          <button type="button" class="skills-btn" :disabled="store.busy" title="选择技能（/）"
            :aria-expanded="skillMenuOpen" @mousedown.prevent @click="openSkills"><AppIcon name="book" />技能</button>
          <ModelPicker />
          <ContextIndicator />
          <button
            v-if="!input.trim() && (store.activeRunId || store.paused)"
            type="button"
            class="send"
            :disabled="store.stopping"
            :aria-label="store.paused ? '继续执行' : '暂停任务'"
            :title="store.paused ? '继续执行' : '暂停展示，当前模型请求或工具完成后挂起'"
            @click="store.control(store.paused ? 'resume' : 'pause')"
          >
            <svg viewBox="0 0 24 24" aria-hidden="true">
              <path v-if="store.paused" d="M8 5 19 12 8 19Z" fill="currentColor" style="stroke:none" />
              <rect v-else x="7" y="7" width="10" height="10" rx="1.5" fill="currentColor" stroke="none" />
            </svg>
          </button>
          <button v-else type="submit" class="send" :disabled="store.busy || !store.currentModel || !input.trim()" aria-label="发送">
            <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 20V4m-7 7 7-7 7 7" /></svg>
          </button>
        </div>
      </form>
      <p class="disclaimer">内容由 AI 生成，请注意甄别</p>
    </div>
  </div>
</template>

<style scoped>
.interrupt { flex: none; margin-left: auto; padding: 4px 9px; border-radius: 8px; border: 1px solid #efdad6; color: #a63929; background: white; cursor: pointer; font-size: 12px; }
.connection { color: #9a6418; font-size: 12px; margin-left: 12px; }
.inbox { width: min(756px, 100%); margin: 0 auto 8px; max-height: 22dvh; overflow-y: auto; padding: 5px 8px; border: 1px solid #e4e9f2; border-radius: 15px; background: #f8faff; }
.queued { display: flex; align-items: center; gap: 6px; padding: 3px 5px; font-size: 13px; color: #3f4c63; }
.queued + .queued { border-top: 1px solid #e9edf5; }
.queued-text { flex: 1; white-space: nowrap; text-overflow: ellipsis; overflow: hidden; }
.queued button { display: grid; place-items: center; width: 28px; height: 28px; color: #526079; background: none; border: 0; cursor: pointer; border-radius: 7px; }
.queued button:hover { color: #235bd7; background: #e6eeff; }
.queued svg { width: 16px; fill: none; stroke: currentColor; stroke-linecap: round; stroke-linejoin: round; stroke-width: 2; }
.next-step { font-size: 12px; color: #235bd7; }
.steer { margin: 12px 0 12px auto; width: fit-content; max-width: 78%; border-radius: 14px; padding: 10px 14px; background: #edf3ff; white-space: pre-wrap; overflow-wrap: anywhere; }

.chat { flex: 1; min-height: 0; display: flex; flex-direction: column; background: #fff; container: chat / inline-size; }

.chat-top { flex: none; height: 56px; display: flex; align-items: center; justify-content: center; padding-inline: 46px; }
.title { font-size: 14px; color: #4b5563; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }

.thread { flex: 1; min-height: 0; overflow-y: auto; padding: 8px 16px 16px; display: flex; flex-direction: column; }
.thread::-webkit-scrollbar { width: 8px; }
.thread::-webkit-scrollbar-thumb { background: #dfe3ea; border-radius: 4px; }
.thread-inner { width: 100%; max-width: 780px; margin: 0 auto; display: flex; flex-direction: column; gap: 14px; }

.bubble { max-width: 78%; padding: 10px 14px; border-radius: 14px; line-height: 1.65; font-size: 14px; animation: rise 0.22s ease-out; }
.bubble.user { position: relative; align-self: flex-end; color: #171717; background: #f2f3f5; border-radius: 18px; }
.message-action { display: grid; place-items: center; width: 30px; height: 30px; border: 0; background: transparent; border-radius: 9px; color: #717a89; cursor: pointer; }
.message-action .icon { width: 16px; height: 16px; }
.message-action:hover, .message-action:focus-visible { color: #243754; background: #eef1f6; }
.user .message-action { position: absolute; right: 100%; top: calc(50% - 15px); }
.assistant .message-action { margin: 6px 0 -12px -6px; }
@media (hover: hover) {
  .bubble:not(:hover):not(:focus-within) .message-action { opacity: 0; }
}
.bubble.user.editing { width: min(100%, 640px); max-width: 100%; box-sizing: border-box; background: #f6f7f9; border: 1px solid #dce2ed; padding: 14px; }
.edit-form textarea { display: block; width: 100%; padding: 0; background: transparent; border: 0; outline: none; resize: vertical; font: inherit; color: inherit; field-sizing: content; min-height: 3lh; max-height: 38dvh; }
.edit-form small { color: #657086; }
.edit-actions { margin-top: 10px; display: flex; justify-content: flex-end; gap: 8px; }
.edit-actions button { border-radius: 18px; background: white; border: 1px solid #dce0e6; padding: 6px 16px; cursor: pointer; font: inherit; }
.edit-actions button[type="submit"] { background: #326af6; color: white; border-color: transparent; }
.edit-actions button:disabled { opacity: .5; cursor: default; }
.bubble.assistant { align-self: stretch; max-width: 100%; min-width: 0; padding: 1px 0 14px; font-size: 15px; line-height: 1.75; }
.bubble p { margin: 0; white-space: pre-wrap; word-break: break-word; }
.bubble .interrupted { margin: 8px 0 0; color: #5d687b; font-size: 13px; }
.stopping-status { color: #5d687b; font-size: 13px; white-space: nowrap; }
.message-skill { color: #98410f; font-weight: 600; overflow-wrap: anywhere; }
@keyframes rise { from { opacity: 0; transform: translateY(6px); } to { opacity: 1; transform: none; } }

.dots { display: inline-flex; gap: 4px; padding: 5px 0; }
.dots i { width: 6px; height: 6px; border-radius: 50%; background: currentColor; opacity: 0.35; animation: bounce 1.2s infinite; }
.dots i:nth-child(2) { animation-delay: 0.15s; }
.dots i:nth-child(3) { animation-delay: 0.3s; }
@keyframes bounce { 0%, 60%, 100% { transform: translateY(0); opacity: 0.35; } 30% { transform: translateY(-4px); opacity: 1; } }

.empty .title { visibility: hidden; }
.empty .thread { flex: none; max-height: 15dvh; padding: 0; }
@media (min-height: 561px) {
  .empty .skill-menu { top: calc(100% + 8px); bottom: auto; max-height: min(240px, 55dvh - 132px); }
  .empty :deep(.picker .panel) { top: calc(100% + 22px); bottom: auto; max-height: min(310px, 55dvh - 132px); }
}
.empty .composer-wrap { margin: auto 0; transform: translateY(-5vh); }
.empty .disclaimer { visibility: hidden; }
.hero { display: flex; align-items: center; justify-content: center; gap: 14px; margin: 0 auto 30px; }
.hero svg { width: 40px; height: 40px; fill: none; stroke: #346bfa; stroke-width: 6; stroke-linecap: round; stroke-linejoin: round; }
.hero h1 { font-size: clamp(24px, 4cqi, 30px); letter-spacing: -.6px; font-weight: 600; color: #1b2029; margin: 0; }
.composer-wrap { flex: none; padding: 0 16px 8px; }
.composer { width: min(780px, 100%); margin: 0 auto; background: #fff; border: 1px solid #dce0e6; border-radius: 23px; box-shadow: 0 5px 22px #2234570a, 0 1px 4px #22345708; padding: 16px 12px 11px; display: flex; flex-direction: column; gap: 16px; transition: border-color .16s, box-shadow .16s; }
.empty .composer { max-width: 700px; gap: 30px; padding-top: 20px; }
.composer:focus-within { border-color: #b7c5dd; box-shadow: 0 5px 24px #22345710; }
.composer-input-row { display: flex; align-items: baseline; gap: 6px; padding: 0 8px; font-size: 15px; }
.composer input { flex: 1; min-width: 0; border: none; outline: none; font: inherit; line-height: 1.6; color: #171717; background: transparent; padding: 0; }
.composer input::placeholder { color: #9299a5; }
.composer-row { display: flex; align-items: center; gap: 8px; }
.skills-btn, .send { display: flex; align-items: center; justify-content: center; cursor: pointer; flex: none; }
.skills-btn { margin-right: auto; background: white; border: 1px solid #e4e7ec; border-radius: 18px; height: 32px; padding: 0 12px; gap: 6px; color: #555e6b; font: inherit; font-size: 13px; }
.skills-btn .icon { width: 15px; height: 15px; }
.skills-btn:hover { background: #f5f7fa; }
.send { width: 34px; height: 34px; border: none; border-radius: 50%; background: #326af6; color: #fff; }
.send:hover:not(:disabled) { background: #2356d7; }
.send:disabled { background: #e9ecf1; color: #929baa; cursor: default; }
.send svg { width: 19px; height: 19px; stroke: currentColor; stroke-width: 2.2; fill: none; stroke-linecap: round; stroke-linejoin: round; }
@container chat (max-width: 430px) {
  .composer-wrap { padding-inline: 10px; }
  .composer-row { gap: 3px; }
  .skills-btn { padding-inline: 8px; }
}
@media (max-height: 560px) {
  .empty .composer-wrap { transform: none; margin: auto 0 0; }
  .hero { display: none; }
}

.disclaimer { margin: 8px 0 0; text-align: center; font-size: 11px; color: #b9bfc9; }

.error { margin: 12px auto 0; color: #b3403a; background: #faeceb; border: 1px solid #f0d2d0; padding: 6px 14px; border-radius: 10px; font-size: 13px; }

.composer { position: relative; }

.skill-menu {
  position: absolute;
  inset-inline: 0;
  bottom: calc(100% + 8px);
  z-index: 5;
  max-height: 240px;
  overflow: auto;
  padding: 4px;
  background: #fff;
  border: 1px solid #e5e8ef;
  border-radius: 12px;
  box-shadow: 0 8px 24px rgba(31, 35, 41, 0.12);
}

.skill-menu ul { margin: 0; padding: 0; list-style: none; }

.skill-menu li {
  display: grid;
  grid-template-columns: minmax(0, 1fr) auto;
  gap: 3px 12px;
  padding: 8px 10px;
  border-radius: 8px;
  cursor: pointer;
}

.skill-menu li[aria-selected="true"] { background: #edf3ff; }
.skill-name { font-weight: 600; overflow-wrap: anywhere; }
.skill-description { grid-column: 1 / -1; }
.skill-version, .skill-description, .skill-status { color: #4b5563; font-size: 13px; }
.skill-status { padding: 8px 10px; }
.selected-skill { min-width: 0; max-width: 45%; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; border: 0; padding: 0; background: transparent; color: #98410f; font: inherit; font-weight: 600; cursor: pointer; }
.selected-skill:hover { text-decoration: underline; }

@media (prefers-reduced-motion: reduce) {
  .bubble, .dots i { animation: none; }
}
</style>

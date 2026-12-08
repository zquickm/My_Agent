<script setup lang="ts">
import { ref, computed, onMounted, nextTick, watch } from 'vue'
import { useChatStore } from '../stores/chat'
import AppIcon from '../components/AppIcon.vue'
import { fetchSkills, type SkillInfo } from '../api/chat'

const store = useChatStore()
const input = ref('')
const inputEl = ref<HTMLInputElement | null>(null)
const threadEl = ref<HTMLElement | null>(null)

const skills = ref<SkillInfo[]>([])
const selectedSkill = ref<string>()
const skillStatus = ref('')
const inputFocused = ref(false)
const skillMenuDismissed = ref(false)
const activeSkillIndex = ref(0)

const skillQuery = computed(() => {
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
  skillMenuDismissed.value = false
  activeSkillIndex.value = 0
}

/** 记录选中的技能，清空菜单查询，等待输入任务正文。 */
function pickSkill(skill: SkillInfo) {
  selectedSkill.value = skill.name
  input.value = ''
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

const title = computed(
  () => store.sessions.find((s) => s.session_id === store.sessionId)?.title || '新对话',
)

onMounted(() => {
  store.init()
  inputEl.value?.focus()
})

async function submit() {
  const text = input.value.trim()
  if (!text || store.busy) return
  const skill = selectedSkill.value
  input.value = ''
  selectedSkill.value = undefined
  await store.send(text, skill)
  await nextTick()
  inputEl.value?.focus()
}

watch(
  () => store.nodes[store.nodes.length - 1]?.text,
  async () => {
    await nextTick()
    threadEl.value?.scrollTo({ top: threadEl.value.scrollHeight })
  },
)
</script>

<template>
  <div class="chat">
    <div class="chat-top">
      <span class="title">{{ title }}</span>
    </div>

    <div class="thread" ref="threadEl">
      <div v-if="store.nodes.length" class="thread-inner">
        <div v-for="node in store.nodes" :key="node.seq" class="bubble" :class="node.role">
          <span class="role">{{ node.role === 'user' ? '我' : 'Agent' }}</span>
          <p v-if="node.text || node.done">
            <span v-if="node.skill" class="message-skill">/{{ node.skill }}</span>{{ node.skill && node.text ? ' ' : '' }}{{ node.text }}<span v-if="!node.done" class="cursor">▍</span>
          </p>
          <div v-else class="dots" role="status" aria-label="正在思考"><i></i><i></i><i></i></div>
        </div>
      </div>

      <!-- 空态：对应 FastGPT 首页的 Logo + 问候语 -->
      <div v-else class="hero">
        <div class="brand-row">
          <span class="logo">M</span>
          <span class="name">My_Agent</span>
        </div>
        <p class="greeting">今天想做什么？</p>
      </div>

      <p v-if="store.error" class="error">出错了：{{ store.error }}</p>
    </div>

    <div class="composer-wrap">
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
            :placeholder="selectedSkill ? undefined : '发消息给 My_Agent，输入 / 选择技能'"
            @focus="inputFocused = true"
            @blur="inputFocused = false"
            @input="onComposerInput"
            @keydown="onComposerKeydown"
          />
        </div>
        <div class="composer-row">
          <span class="hint">回车发送</span>
          <button type="submit" class="send" :disabled="store.busy || !input.trim()" aria-label="发送">
            <AppIcon name="send" />
          </button>
        </div>
      </form>
      <p class="disclaimer">内容由 AI 生成，请注意甄别</p>
    </div>
  </div>
</template>

<style scoped>
.chat { flex: 1; min-height: 0; display: flex; flex-direction: column; background: #fff; }

.chat-top { flex: none; height: 56px; display: flex; align-items: center; justify-content: center; }
.title { font-size: 14px; color: #4b5563; }

.thread { flex: 1; min-height: 0; overflow-y: auto; padding: 8px 16px 16px; display: flex; flex-direction: column; }
.thread::-webkit-scrollbar { width: 8px; }
.thread::-webkit-scrollbar-thumb { background: #dfe3ea; border-radius: 4px; }
.thread-inner { width: 100%; max-width: 780px; margin: 0 auto; display: flex; flex-direction: column; gap: 14px; }

.bubble { max-width: 78%; padding: 10px 14px; border-radius: 14px; line-height: 1.65; font-size: 14px; animation: rise 0.22s ease-out; }
.bubble.user { align-self: flex-end; color: #171717; }
.bubble.assistant { align-self: flex-start; background: #fff; border: 1px solid #e8ebf0; border-bottom-left-radius: 4px; box-shadow: 0 1px 2px rgba(31, 35, 41, 0.04); }
.role { display: block; font-size: 11px; opacity: 0.55; margin-bottom: 3px; letter-spacing: 0.05em; }
.bubble p { margin: 0; white-space: pre-wrap; word-break: break-word; }
.message-skill { color: #98410f; font-weight: 600; overflow-wrap: anywhere; }
.cursor { animation: blink 1s infinite; }
@keyframes blink { 50% { opacity: 0; } }
@keyframes rise { from { opacity: 0; transform: translateY(6px); } to { opacity: 1; transform: none; } }

.dots { display: inline-flex; gap: 4px; padding: 5px 0; }
.dots i { width: 6px; height: 6px; border-radius: 50%; background: currentColor; opacity: 0.35; animation: bounce 1.2s infinite; }
.dots i:nth-child(2) { animation-delay: 0.15s; }
.dots i:nth-child(3) { animation-delay: 0.3s; }
@keyframes bounce { 0%, 60%, 100% { transform: translateY(0); opacity: 0.35; } 30% { transform: translateY(-4px); opacity: 1; } }

.hero { margin: auto; text-align: center; }
.brand-row { display: flex; align-items: center; justify-content: center; gap: 12px; }
.logo { width: 44px; height: 44px; border-radius: 12px; background: linear-gradient(135deg, #3370ff, #7c5cff); color: #fff; font-size: 20px; font-weight: 800; display: flex; align-items: center; justify-content: center; }
.name { font-size: 26px; font-weight: 800; color: #1f2329; }
.greeting { margin: 14px 0 0; font-size: 20px; font-weight: 600; color: #1f2329; }

.composer-wrap { flex: none; padding: 0 16px 8px; }
.composer { width: min(780px, 100%); margin: 0 auto; background: #fff; border: 1px solid #e5e8ef; border-radius: 16px; box-shadow: 0 4px 18px rgba(31, 35, 41, 0.07); padding: 12px 14px 10px; display: flex; flex-direction: column; gap: 6px; }
.composer-input-row { display: flex; align-items: baseline; gap: 6px; padding: 2px 4px; font-size: 14px; }
.composer input { flex: 1; min-width: 0; border: none; outline: none; font: inherit; color: #171717; background: transparent; padding: 0; }
.composer input::placeholder { color: #a0a6b0; }
.composer input:disabled { opacity: 0.6; }
.composer-row { display: flex; align-items: center; justify-content: space-between; }
.hint { font-size: 12px; color: #b0b6c0; }
.send { width: 36px; height: 36px; border: none; border-radius: 10px; background: #3370ff; color: #fff; cursor: pointer; display: flex; align-items: center; justify-content: center; transition: background 0.15s, transform 0.05s, opacity 0.15s; }
.send:hover:not(:disabled) { background: #2b5fd9; }
.send:active:not(:disabled) { transform: translateY(1px); }
.send:disabled { opacity: 0.4; cursor: not-allowed; }
.send .icon { width: 17px; height: 17px; }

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
  .bubble, .cursor, .dots i { animation: none; }
}
</style>

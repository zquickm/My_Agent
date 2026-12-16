<script setup lang="ts">
import { ref, computed, onMounted, nextTick, watch } from 'vue'
import { useChatStore } from '../stores/chat'
import ContextIndicator from '../components/ContextIndicator.vue'
import ModelPicker from '../components/ModelPicker.vue'
import MarkdownRenderer from '../components/MarkdownRenderer.vue'
import AppIcon from '../components/AppIcon.vue'
import ActivityLog from '../components/ActivityLog.vue'
import { fetchSkills, type SkillInfo } from '../api/chat'

const store = useChatStore()
const input = ref('')
const inputEl = ref<HTMLInputElement | null>(null)
const threadEl = ref<HTMLElement | null>(null)

const skills = ref<SkillInfo[]>([])
const selectedSkill = ref<string>()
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
  input.value = ''
  selectedSkill.value = undefined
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
    </div>

    <div class="thread" ref="threadEl" @scroll.passive="trackScroll">
      <div v-if="store.nodes.length" :key="store.sessionId" class="thread-inner">
        <div v-for="node in store.nodes" :key="node.seq" class="bubble" :class="node.role">
          <p v-if="node.role === 'user'">
            <span v-if="node.skill" class="message-skill">/{{ node.skill }}</span>{{ node.skill && node.text ? ' ' : '' }}{{ node.text }}
          </p>
          <template v-else>
            <template v-for="(part, index) in node.parts" :key="part.seq">
              <ActivityLog v-if="part.kind === 'group'" :items="part.items" :session="store.sessionId" />
              <MarkdownRenderer v-else :text="part.text" :streaming="!node.done && index === node.parts.length - 1" />
            </template>
            <p v-if="node.interrupted" class="interrupted">已中断</p>
            <div v-if="!node.done && node.parts.at(-1)?.kind !== 'text'" class="dots" role="status" aria-label="正在思考"><i></i><i></i><i></i></div>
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
            :placeholder="selectedSkill ? undefined : '输入你的问题，或按 / 选择技能'"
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
          <span v-if="store.stopping" class="stopping-status" role="status">正在停止…</span>
          <button
            v-if="store.activeRunId"
            type="button"
            class="send"
            :disabled="store.stopping"
            :aria-label="store.stopping ? '正在停止' : '停止生成'"
            :title="store.stopping ? '正在停止' : '停止生成'"
            @click="store.stop"
          >
            <svg viewBox="0 0 24 24" aria-hidden="true">
              <rect x="7" y="7" width="10" height="10" rx="1.5" fill="currentColor" stroke="none" />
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
.chat { flex: 1; min-height: 0; display: flex; flex-direction: column; background: #fff; container: chat / inline-size; }

.chat-top { flex: none; height: 56px; display: flex; align-items: center; justify-content: center; padding-inline: 46px; }
.title { font-size: 14px; color: #4b5563; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }

.thread { flex: 1; min-height: 0; overflow-y: auto; padding: 8px 16px 16px; display: flex; flex-direction: column; }
.thread::-webkit-scrollbar { width: 8px; }
.thread::-webkit-scrollbar-thumb { background: #dfe3ea; border-radius: 4px; }
.thread-inner { width: 100%; max-width: 780px; margin: 0 auto; display: flex; flex-direction: column; gap: 14px; }

.bubble { max-width: 78%; padding: 10px 14px; border-radius: 14px; line-height: 1.65; font-size: 14px; animation: rise 0.22s ease-out; }
.bubble.user { align-self: flex-end; color: #171717; background: #f2f3f5; border-radius: 18px; }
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

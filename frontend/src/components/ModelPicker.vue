<script setup lang="ts">
import { nextTick, ref, watch } from 'vue'
import { useChatStore } from '../stores/chat'
import AppIcon from './AppIcon.vue'

const store = useChatStore()
const labels: Record<string, string> = { off: '关闭', low: '低', medium: '中', high: '高', max: '最高' }
const modes: Record<string, string> = { off: '关闭思考', low: '轻度思考', medium: '中等思考', high: '深度思考', max: '最高强度' }
const open = ref(false)
const trigger = ref<HTMLButtonElement>()
const panel = ref<HTMLDivElement>()

function close() {
  open.value = false
  trigger.value?.focus()
}

async function toggle() {
  if (open.value) return close()
  open.value = true
  await nextTick()
  panel.value?.querySelector<HTMLButtonElement>('[aria-pressed="true"]')?.focus({ preventScroll: true })
}

function leave(event: FocusEvent) {
  if (!(event.currentTarget as HTMLElement).contains(event.relatedTarget as Node | null)) open.value = false
}

watch(() => [store.busy, store.sessionId], () => { open.value = false })
</script>

<template>
  <div v-if="store.currentModel" class="picker" @focusout="leave" @keydown.esc.stop="close">
    <button ref="trigger" class="trigger" type="button" title="选择模型和思考强度"
      aria-haspopup="dialog" :aria-expanded="open" :disabled="store.busy" @click="toggle">
      <span class="model">{{ store.currentModel.name }}</span>
      <span v-if="store.choice.reasoning_effort" class="level">
        {{ modes[store.choice.reasoning_effort] ?? store.choice.reasoning_effort }}
      </span>
      <AppIcon name="arrow" class="caret" />
    </button>
    <div v-if="open" ref="panel" class="panel" role="dialog" aria-label="模型设置" @mousedown.prevent>
      <div class="heading">选择模型</div>
      <button v-for="model in store.catalog.models" :key="model.id" class="option" type="button"
        :aria-pressed="model.id === store.choice.model" @click="model.id !== store.choice.model && store.choose(model.id)">
        <span>{{ model.name }}</span>
        <AppIcon v-if="model.id === store.choice.model" name="check" />
      </button>
      <div v-if="store.currentModel.reasoning_levels.length" class="strength">
        <div class="heading">思考强度</div>
        <div class="segments">
          <button v-for="level in store.currentModel.reasoning_levels" :key="level" type="button"
            :aria-pressed="level === store.choice.reasoning_effort" @click="store.choose(store.choice.model, level); close()">
            {{ labels[level] ?? level }}
          </button>
        </div>
      </div>
    </div>
  </div>
</template>

<style scoped>
.picker { min-width: 0; position: relative; }
button { font: inherit; color: inherit; cursor: pointer; background: transparent; border: none; }
button:focus-visible { outline: 2px solid #779cff; outline-offset: -2px; }
.trigger, .option { display: flex; gap: 8px; align-items: center; padding: 8px 10px; border-radius: 10px; font-size: 13px; color: #373d48; }
.trigger { max-width: 100%; white-space: nowrap; }
.trigger:hover, .trigger[aria-expanded=true], .option:hover { background: #f2f4f7; }
.trigger:disabled { opacity: .55; cursor: default; }
.model { overflow: hidden; text-overflow: ellipsis; font-weight: 550; }
.level { color: #737b89; font-size: 12px; border-left: 1px solid #dce0e6; padding-left: 9px; line-height: 1.1; }
.caret { transform: rotate(90deg); width: 14px; height: 14px; color: #7d8591; flex: none; }
.trigger[aria-expanded=true] .caret { transform: rotate(-90deg); }
.panel { position: absolute; z-index: 6; right: 0; bottom: calc(100% + 10px); background: white; width: min(260px, 100cqi - 40px); border-radius: 16px; padding: 7px; border: 1px solid #e6e8ec; box-shadow: 0 9px 35px #132c4d16, 0 2px 6px #132c4d08; max-height: min(310px, 45dvh); overflow: auto; }
.heading { font-size: 12px; color: #767e8b; padding: 6px 10px; }
.option { justify-content: space-between; width: 100%; padding-block: 10px; font-size: 14px; overflow-wrap: anywhere; }
.option[aria-pressed=true] { color: #245fd8; background: #f0f5ff; font-weight: 550; }
.option .icon { width: 16px; height: 16px; flex: none; }
.strength { margin: 7px 3px 3px; border-top: 1px solid #edf0f4; padding-top: 4px; }
.segments { display: flex; background: #f2f4f7; padding: 3px; border-radius: 10px; }
.segments button { flex: 1; font-size: 13px; padding: 6px 0; color: #5e6674; border-radius: 8px; }
.segments button:hover { color: #245fd8; }
.segments button[aria-pressed=true] { color: #1b2537; background: white; box-shadow: 0 1px 4px #0a1e4021; }
@container chat (max-width: 380px) {
  .panel { right: -40px; }
  .trigger { gap: 5px; padding: 7px 4px; font-size: 12px; }
}
</style>

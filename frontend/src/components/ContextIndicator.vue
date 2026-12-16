<script setup lang="ts">
import { computed, ref } from 'vue'
import { useChatStore } from '../stores/chat'
import { usageView } from '../stores/context'

const store = useChatStore()
const usage = computed(() => store.contextUsage)
const view = computed(() => usageView(usage.value, store.choice.model))
const open = ref(false)
const number = new Intl.NumberFormat('zh-CN')
</script>

<template>
  <div v-if="view && usage" class="meter" :class="{ extended: view.extended }"
    @mouseenter="open = true" @mouseleave="open = false">
    <button type="button" :aria-label="'上下文窗口已使用 ' + view.percent" :aria-expanded="open"
      @focus="open = true" @blur="open = false" @click="open = true" @keydown.esc.stop="open = false">
      <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke-width="3" aria-hidden="true">
        <circle cx="12" cy="12" r="9" stroke="#e3e7ed" />
        <circle cx="12" cy="12" r="9" stroke="currentColor" pathLength="100" transform="rotate(-90 12 12)"
          :stroke-dasharray="view.fill + ' 100'" />
      </svg>
    </button>
    <div v-if="open" class="info">
      <strong>上下文窗口 <span>{{ view.percent }}</span></strong>
      <p>{{ usage.estimated ? '估算' : 'API 返回' }} · {{ number.format(usage.used_tokens) }} /
        {{ number.format(usage.context_window) }} Tokens</p>
      <p v-if="view.extended" class="extended">已临时扩展上下文</p>
      <dl>
        <div v-for="row in view.rows" :key="row.label">
          <dt>{{ row.label }}</dt><dd>{{ number.format(row.tokens) }}</dd>
        </div>
      </dl>
      <small>最近一次请求的用量，分类为估算值</small>
    </div>
  </div>
</template>

<style scoped>
.meter { flex: none; color: #4674c5; }
button { display: grid; place-items: center; color: inherit; width: 30px; height: 32px; background: none; border: none; border-radius: 10px; cursor: pointer; padding: 0; }
button:hover, button:focus-visible { background: #f2f4f7; }
.info { position: absolute; z-index: 7; right: 12px; bottom: 49px; width: min(270px, 100cqi - 60px); box-sizing: border-box; padding: 15px; border-radius: 16px; background: white; border: 1px solid #e6e8ec; box-shadow: 0 9px 35px #132c4d16; font-size: 13px; font-variant-numeric: tabular-nums; color: #373d48; max-height: 60dvh; overflow-y: auto; }
strong, dl div { display: flex; justify-content: space-between; }
p, small { color: #687388; margin: 6px 0 0; font-size: 12px; }
dl { border-top: 1px solid #edf0f4; padding-top: 7px; margin: 10px 0; line-height: 1.8; }
dd { margin: 0; }
.extended { color: #ae560b; }
</style>

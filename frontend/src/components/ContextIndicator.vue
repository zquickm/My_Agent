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
      <dl aria-label="上下文构成（估算）">
        <div v-for="row in view.rows" :key="row.label" class="share" :style="{ '--share': row.percent }">
          <dt>{{ row.label }}</dt><dd>{{ row.percent }}</dd>
        </div>
      </dl>
      <div class="share cache" :style="{ '--share': view.cachePercent }">
        <span>缓存命中率</span><span>{{ view.cachePercent ?? '--' }}</span>
      </div>
      <small>最近一次请求 · 分类占比为估算值</small>
    </div>
  </div>
</template>

<style scoped>
.meter { flex: none; color: #4674c5; padding-top: 8px; margin-top: -8px; }
button { display: grid; place-items: center; color: inherit; width: 30px; height: 32px; background: none; border: none; border-radius: 10px; cursor: pointer; padding: 0; }
button:hover, button:focus-visible { background: #f2f4f7; }
.info { position: absolute; z-index: 7; right: 12px; bottom: 49px; width: min(270px, 100cqi - 60px); box-sizing: border-box; padding: 15px; border-radius: 16px; background: white; border: 1px solid #e6e8ec; box-shadow: 0 9px 35px #132c4d16; font-size: 13px; font-variant-numeric: tabular-nums; color: #373d48; max-height: 60dvh; overflow-y: auto; }
strong { display: flex; justify-content: space-between; font-size: 14px; }
strong span { color: #4674c5; }
p, small { display: block; color: #687388; margin: 6px 0 0; font-size: 12px; }
small { margin-top: 12px; }
dl { display: grid; gap: 10px; border-block: 1px solid #edf0f4; padding: 12px 0; margin: 12px 0; }
dd { margin: 0; }
.share { display: grid; grid-template-columns: 1fr auto; row-gap: 5px; line-height: 1.3; }
.share::before, .share::after {
  content: '';
  grid-area: 2 / 1 / 3 / -1;
  height: 4px;
  border-radius: 4px;
  background: #edf0f5;
}
.share::after { width: var(--share, 0%); background: var(--bar, #638bd4); }
.cache { --bar: #279880; font-weight: 600; }
.cache span:last-child { color: #187661; }
.extended { color: #ae560b; }
@media (max-height: 680px) {
  .info { max-height: calc(100dvh - 130px); padding-block: 12px; }
  dl { gap: 7px; margin-block: 8px; padding-block: 8px; }
  .share { row-gap: 3px; }
  small { margin-top: 8px; }
}
</style>

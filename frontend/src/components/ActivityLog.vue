<script setup lang="ts">
import { computed, onUnmounted, ref, watch } from 'vue'
import type { Activity } from '../stores/activity'
import ActivityRow from './ActivityRow.vue'
import AppIcon from './AppIcon.vue'

const props = defineProps<{ items: Activity[]; session: string }>()
const expanded = ref(true)
const now = ref(Date.now() / 1000)
const active = computed(() => props.items.filter(item => item.status === 'running').length)
const problems = computed(() => props.items.filter(item => ['error', 'timeout'].includes(item.status)).length)
const stopped = computed(() => props.items.filter(item => item.status === 'interrupted').length)
const summary = computed(() => {
  const counts = { skill: 0, agent: 0, tool: 0 }
  for (const item of props.items) counts[item.kind]++
  return [
    counts.skill && `${counts.skill} 项技能`,
    counts.tool && `${counts.tool} 次工具调用`,
    counts.agent && `${counts.agent} 个子任务`,
  ].filter(Boolean).join(' · ')
})

let timer: number | undefined
watch(active, count => {
  window.clearInterval(timer)
  if (count) timer = window.setInterval(() => { now.value = Date.now() / 1000 }, 500)
}, { immediate: true })
onUnmounted(() => window.clearInterval(timer))
</script>

<template>
  <section class="activity-log" aria-label="执行记录">
    <button class="summary" type="button" :aria-expanded="expanded" @click="expanded = !expanded">
      <AppIcon name="timeline" />
      <span class="caption">{{ active ? '正在执行' : '执行记录' }}</span>
      <span class="counts">{{ summary }}</span>
      <span v-if="problems" class="issue">{{ problems }} 项异常</span>
      <span v-else-if="stopped" class="stopped">{{ stopped }} 项中断</span>
      <AppIcon name="arrow" class="arrow" :class="{ expanded }" />
    </button>
    <div v-if="expanded" class="steps">
      <ActivityRow v-for="item in items" :key="item.seq" :item="item" :now="now" :session="session" />
    </div>
  </section>
</template>

<style scoped>
.activity-log { margin: 9px 0 14px; min-width: 0; font-size: 13px; line-height: 1.55; }
.summary { width: 100%; display: flex; align-items: center; text-align: left; gap: 9px; font: inherit; background: transparent; color: #70757d; cursor: pointer; border: 0; padding: 6px 3px; border-radius: 6px; }
.summary:hover { color: #22272e; }
.caption { color: #454a52; font-weight: 550; flex-shrink: 0; }
.counts { font-size: 12px; }
.issue, .stopped { white-space: nowrap; font-size: 12px; }
.issue { color: #b14429; }
@container chat (max-width: 490px) {
  .summary { display: grid; grid-template-columns: 16px auto 1fr auto; gap: 2px 7px; }
  .counts { grid-row: 2; grid-column: 2 / -1; }
  .arrow { grid-column: 4; }
}
.icon { width: 16px; height: 16px; flex-shrink: 0; }
.arrow { width: 13px; height: 13px; transition: transform .16s; }
.expanded { transform: rotate(90deg); }
.steps { margin-top: 3px; }
@media (prefers-reduced-motion: reduce) { .arrow { transition: none; } }
</style>

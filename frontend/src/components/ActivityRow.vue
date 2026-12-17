<script setup lang="ts">
import { computed, nextTick, ref } from 'vue'
import { interruptAgent } from '../api/chat'
import type { Activity, Status } from '../stores/activity'
import AppIcon from './AppIcon.vue'

const props = defineProps<{ item: Activity; now: number; session: string }>()
const open = ref(false)
const stopping = ref(false)
const notice = ref('')
const step = ref<HTMLElement>()

async function toggle() {
  open.value = !open.value
  if (!open.value) return
  await nextTick()
  const row = step.value
  const thread = row?.closest('.thread')
  if (row && thread && row.getBoundingClientRect().bottom > thread.getBoundingClientRect().bottom) {
    row.scrollIntoView({ block: row.offsetHeight > thread.clientHeight ? 'start' : 'nearest' })
  }
}
const labels: Record<Status, string> = {
  pending: '等待执行', skipped: '已跳过', running: '运行中', completed: '已完成', error: '失败', timeout: '超时', interrupted: '已中断',
}
const modes: Record<string, string> = { spawn: '独立', fork: 'Fork', resume: '追加' }
const info = computed(() => {
  const { name, args, kind } = props.item
  if (kind === 'agent') return { icon: 'agents', action: name, detail: String(args.task ?? args.message ?? '') }
  if (kind === 'skill') return { icon: 'book', action: '加载技能', detail: '/' + name }
  switch (name) {
    case 'read_file': return { icon: 'file', action: '读取文件', detail: String(args.path ?? '') }
    case 'list_directory': return { icon: 'folder', action: '浏览目录', detail: String(args.path ?? '.') }
    case 'search_file': return { icon: 'search', action: '搜索', detail: String(args.query ?? '') }
    case 'calculate': return { icon: 'terminal', action: '计算', detail: String(args.expression ?? '') }
    case 'text_stats': return { icon: 'terminal', action: '统计文本', detail: name }
    case 'get_current_time': return { icon: 'tool', action: '查询时间', detail: name }
    case 'sam3_segment': return { icon: 'tool', action: '分割图像', detail: String(args.image_path ?? '') }
    default: return { icon: 'tool', action: '调用工具', detail: name }
  }
})
const duration = computed(() => {
  if (props.item.status === 'pending' || props.item.status === 'skipped') return ''
  const diff = Math.max(0, (props.item.end ?? props.now) - props.item.start)
  if (diff < 1) return '<1 秒'
  if (diff < 60) return Math.floor(diff) + ' 秒'
  return Math.floor(diff / 60) + ' 分 ' + Math.floor(diff % 60) + ' 秒'
})
const current = computed(() => props.item.children.find(child => child.status === 'running'))
const result = computed(() => {
  const text = props.item.output
  if (props.item.kind !== 'tool') return text
  try { return JSON.stringify(JSON.parse(text), null, 2) } catch { return text }
})

async function interrupt() {
  const { agentId, runId } = props.item
  if (!agentId || !runId || stopping.value) return
  stopping.value = true
  notice.value = ''
  try {
    await interruptAgent(props.session, agentId, runId)
  } catch (error) {
    notice.value = error instanceof Error ? error.message : '中断失败'
    stopping.value = false
  }
}
</script>

<template>
  <div ref="step" class="step" :class="[item.kind, item.status]">
    <button type="button" class="row" :aria-expanded="open" @click="toggle">
      <span class="marker"><AppIcon :name="info.icon" /></span>
      <span class="action">{{ info.action }}</span>
      <span class="detail" :title="info.detail">{{ info.detail }}</span>
      <span v-if="item.kind === 'agent' && item.mode" class="mode">{{ modes[item.mode] ?? item.mode }}</span>
      <span class="state" :title="labels[item.status]">
        <i v-if="item.status === 'running'" class="spin" />
        <span v-else-if="item.status === 'pending' || item.status === 'skipped'" aria-hidden="true">—</span>
        <AppIcon v-else :name="item.status === 'completed' ? 'check' : 'alert'" />
        <span v-if="item.status !== 'completed' || item.kind === 'agent'">{{ labels[item.status] }}</span>
      </span>
      <span class="elapsed">{{ duration }}</span>
      <AppIcon class="caret" name="arrow" :class="{ open }" />
    </button>
    <div v-if="item.error" class="subline failure" role="alert">{{ item.error }}</div>
    <div v-if="item.kind === 'agent' && !open && current" class="subline">
      {{ current.kind === 'skill' ? '正在加载技能' : '正在调用' }} {{ current.name }}
    </div>
    <div v-if="open" class="content">
      <template v-if="item.kind === 'agent'">
        <div class="meta">
          <span>{{ item.temporary ? '临时角色' : '子智能体' }}</span>
          <span v-if="item.agentId" :title="item.agentId">#{{ item.agentId.slice(0, 8) }}</span>
          <span v-if="item.mode">{{ modes[item.mode] ?? item.mode }}</span>
          <button v-if="item.runId && item.status === 'running'" class="stop" type="button" :disabled="stopping" @click="interrupt">
            <AppIcon name="stop" />{{ stopping ? '正在中断' : '中断任务' }}
          </button>
        </div>
        <div v-if="notice && item.status === 'running'" role="alert">{{ notice }}</div>
        <p class="task">{{ info.detail }}</p>
        <div v-if="item.children.length" class="nested">
          <ActivityRow v-for="child in item.children" :key="child.seq" :item="child" :now="now" :session="session" />
        </div>
        <template v-if="result">
          <div class="label">{{ item.status === 'running' ? '正在输出' : '子任务输出' }}</div>
          <p class="report">{{ result }}</p>
        </template>
        <span v-else-if="item.status === 'running'" class="label">正在处理任务…</span>
      </template>
      <template v-else-if="item.kind === 'skill'">
        <div class="meta">{{ item.callId === 'manual' ? '用户指定' : '模型按需加载' }}
          <span v-if="item.version">v{{ item.version }}</span>
        </div>
        <p v-if="item.description">{{ item.description }}</p>
        <p v-if="result && (!item.description || item.status === 'error')">{{ result }}</p>
      </template>
      <template v-else>
        <div class="label">{{ item.name }} · 参数</div>
        <pre>{{ JSON.stringify(item.args, null, 2) }}</pre>
        <div class="label">{{ item.status === 'error' ? '错误信息' : '返回结果' }}</div>
        <pre>{{ result || (item.status === 'running' ? '等待返回…' : '无输出') }}</pre>
      </template>
    </div>
  </div>
</template>

<style scoped>
.step { position: relative; min-width: 0; color: #555c66; --line: #e4e7eb; scroll-margin-block: 12px; }
.step:not(:last-child)::before { content: ''; position: absolute; top: 27px; bottom: -8px; left: 11px; width: 1px; background: var(--line); }
.row { color: inherit; font: inherit; text-align: left; width: 100%; display: flex; align-items: center; min-height: 36px; border: 0; border-radius: 8px; gap: 9px; padding: 5px 7px 5px 0; background: transparent; cursor: pointer; }
.row:hover, .row:focus-visible { background: #f5f6f8; color: #16191e; }
.icon { width: 16px; height: 16px; flex-shrink: 0; }
.marker { width: 23px; display: grid; place-items: center; flex-shrink: 0; color: #707987; }
.action { flex-shrink: 0; color: #343942; max-width: 34%; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.agent > .row .action { font-weight: 600; }
.agent > .row .marker { color: #4564ac; }
.skill > .row .marker { color: #a16732; }
.detail { overflow: hidden; white-space: nowrap; text-overflow: ellipsis; color: #6e7580; flex: 1; min-width: 0; }
.tool > .row .detail, .skill > .row .detail, pre { font: 12px/1.6 Consolas, 'SFMono-Regular', monospace; }
.mode { color: #777e89; font-size: 11px; }
.state, .elapsed { flex-shrink: 0; color: #767e88; font-size: 12px; display: inline-flex; align-items: center; gap: 4px; }
.elapsed { font-variant-numeric: tabular-nums; justify-content: end; min-width: 38px; }
.state .icon { width: 14px; height: 14px; stroke-width: 2.2; }
.completed > .row .state .icon { color: #328064; }
.running > .row .state { color: #285cb7; }
.error > .row .state, .timeout > .row .state, [role=alert] { color: #af422e; }
.spin { display: inline-block; border: 1.6px solid #cad8f5; border-top-color: #3366cc; width: 12px; height: 12px; border-radius: 50%; animation: spin .85s linear infinite; }
@keyframes spin { to { transform: rotate(360deg); } }
.caret { width: 12px; height: 12px; color: #858c95; transition: transform .15s; }
.open { transform: rotate(90deg); }
.subline { margin-left: 32px; padding-bottom: 5px; color: #6e7580; font-size: 12px; }
.subline.failure { color: #af422e; overflow-wrap: anywhere; }
.content { margin: 1px 0 8px 31px; background: #f7f8fa; border-radius: 9px; border: 1px solid #e8ebee; padding: 11px 14px; overflow-wrap: anywhere; }
.meta, .label { display: flex; align-items: center; gap: 10px; font-size: 12px; color: #68717c; flex-wrap: wrap; }
p, pre { margin: 6px 0 0; white-space: pre-wrap; overflow-wrap: anywhere; }
pre, .report, .task { overflow: auto; max-height: 260px; color: #333943; }
pre + .label, .task + .label { margin-top: 12px; }
.nested { margin: 8px 0; border-top: 1px solid var(--line); padding-top: 5px; }
.nested .content { background: white; }
.stop { display: flex; align-items: center; gap: 4px; color: #a63929; border: 1px solid #eccfc9; border-radius: 6px; padding: 3px 7px; background: white; font: inherit; cursor: pointer; margin-left: auto; }
.stop .icon { width: 13px; height: 13px; fill: currentColor; }
.stop:disabled { opacity: .6; cursor: wait; }
@container chat (max-width: 490px) {
  .row { gap: 5px; }
  .mode, .elapsed { display: none; }
  .content { margin-left: 17px; padding: 8px; }
  .state { font-size: 11px; }
}
@media (prefers-reduced-motion: reduce) { .spin { animation: none; } .caret { transition: none; } }
</style>

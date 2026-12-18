export const categories = {
  system: '系统提示词', tools: '工具定义', memory: '项目与会话记忆', skills: 'Skill 正文',
  history: '历史对话与摘要', tool_results: '工具结果', current_task: '当前任务',
}

export interface ContextUsage {
  model: string
  used_tokens: number
  context_window: number
  estimated: boolean
  cacheHitRate?: number
  breakdown: Partial<Record<keyof typeof categories, number>>
}

export function readUsage(payload: Record<string, unknown>): ContextUsage | undefined {
  const { model, used_tokens, context_window, estimated, breakdown } = payload
  if (typeof model !== 'string' || typeof estimated !== 'boolean'
    || typeof used_tokens !== 'number' || !Number.isSafeInteger(used_tokens) || used_tokens < 0
    || typeof context_window !== 'number' || !Number.isSafeInteger(context_window) || context_window <= 0
    || !breakdown || typeof breakdown !== 'object') return
  // 缓存只覆盖输入，旧记录和估算快照没有可用的命中率。
  const { prompt_tokens: prompt, cache_hit_tokens: hit } = payload
  const cacheHitRate = !estimated && typeof prompt === 'number' && Number.isSafeInteger(prompt) && prompt > 0
    && typeof hit === 'number' && Number.isSafeInteger(hit) && hit >= 0 && hit <= prompt
    ? hit / prompt : undefined
  return { model, used_tokens, context_window, estimated, breakdown, cacheHitRate }
}

export function usageView(usage: ContextUsage | undefined, model?: string) {
  if (!usage || usage.model !== model) return
  const ratio = usage.used_tokens / usage.context_window
  // 按累计占比舍入到千分位，再取相邻差值，保证各项显示值合计为 100.0%。
  let cumulative = 0
  let allocated = 0
  const keys = (Object.keys(categories) as (keyof typeof categories)[])
    .filter(key => key !== 'memory' || usage.breakdown.memory)
  const rows = keys.map(key => {
    cumulative += usage.breakdown[key] ?? 0
    const target = usage.used_tokens ? Math.round(cumulative / usage.used_tokens * 1000) : 0
    const percent = ((target - allocated) / 10).toFixed(1) + '%'
    allocated = target
    return { label: categories[key], percent }
  })
  return {
    percent: (ratio * 100).toFixed(1) + '%',
    fill: Math.min(100, ratio * 100),
    extended: usage.used_tokens > usage.context_window,
    rows,
    cachePercent: usage.cacheHitRate === undefined ? undefined : (usage.cacheHitRate * 100).toFixed(1) + '%',
  }
}

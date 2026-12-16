export const categories = {
  system: '系统提示词', tools: '工具定义', skills: 'Skill 正文',
  history: '历史对话与摘要', tool_results: '工具结果', current_task: '当前任务',
}

export interface ContextUsage {
  model: string
  used_tokens: number
  context_window: number
  estimated: boolean
  breakdown: Partial<Record<keyof typeof categories, number>>
}

export function readUsage(payload: Record<string, unknown>): ContextUsage | undefined {
  const { model, used_tokens, context_window, estimated, breakdown } = payload
  if (typeof model !== 'string' || typeof estimated !== 'boolean'
    || typeof used_tokens !== 'number' || !Number.isSafeInteger(used_tokens) || used_tokens < 0
    || typeof context_window !== 'number' || !Number.isSafeInteger(context_window) || context_window <= 0
    || !breakdown || typeof breakdown !== 'object') return
  return { model, used_tokens, context_window, estimated, breakdown }
}

export function usageView(usage: ContextUsage | undefined, model?: string) {
  if (!usage || usage.model !== model) return
  const ratio = usage.used_tokens / usage.context_window
  return {
    percent: (ratio * 100).toFixed(1) + '%',
    fill: Math.min(100, ratio * 100),
    extended: usage.used_tokens > usage.context_window,
    rows: (Object.keys(categories) as (keyof typeof categories)[])
      .map(key => ({ label: categories[key], tokens: usage.breakdown[key] ?? 0 })),
  }
}

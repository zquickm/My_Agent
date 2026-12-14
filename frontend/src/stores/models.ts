import type { ChatEvent, ModelCatalog } from '../api/chat'

export interface Selection {
  model: string
  reasoning_effort: string | null
}

export function resolveSelection(catalog: ModelCatalog, model?: unknown, effort?: unknown): Selection {
  const selected = catalog.models.find(m => m.id === model)
    ?? catalog.models.find(m => m.id === catalog.default_model)
  if (!selected) throw new Error('未找到默认模型')
  return {
    model: selected.id,
    reasoning_effort: model === selected.id && typeof effort === 'string' && selected.reasoning_levels.includes(effort)
      ? effort : selected.default_effort,
  }
}

export function restoreSelection(catalog: ModelCatalog, history: ChatEvent[], draft: string | null, last: string | null) {
  const recorded = history.slice().reverse().find(e => e.type === 'agent_start' && e.payload.model)?.payload
  for (const value of [draft, recorded, last]) {
    if (!value) continue
    try {
      const choice = typeof value === 'string' ? JSON.parse(value) : value
      if (catalog.models.some(m => m.id === choice?.model)) {
        return resolveSelection(catalog, choice.model, choice.reasoning_effort)
      }
    } catch {
      // 忽略损坏的本地偏好，继续从会话记录恢复。
    }
  }
  return resolveSelection(catalog)
}

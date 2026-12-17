import type { ChatEvent } from '../api/chat'

export type Status = 'pending' | 'skipped' | 'running' | 'completed' | 'error' | 'timeout' | 'interrupted'
export interface Activity {
  seq: number
  kind: 'tool' | 'skill' | 'agent'
  name: string
  callId: string
  operationId?: string
  args: Record<string, unknown>
  output: string
  error?: string
  description: string
  status: Status
  start: number
  end?: number
  version?: string
  agentId?: string
  runId?: string
  mode?: string
  temporary?: boolean
  children: Activity[]
}

export type Part =
  | { kind: 'steer'; seq: number; text: string }
  | { kind: 'text'; seq: number; text: string }
  | { kind: 'group'; seq: number; items: Activity[] }

function object(value: unknown): Record<string, unknown> {
  if (typeof value === 'string') {
    try { value = JSON.parse(value) } catch { return {} }
  }
  return value && typeof value === 'object' && !Array.isArray(value)
    ? value as Record<string, unknown> : {}
}

function resultStatus(status: unknown): Status {
  if (status === 'interrupted' || status === 'timeout' || status === 'completed') return status
  return 'error'
}

function complete(item: Activity, status: Status, ts: number) {
  item.status = status
  item.end ??= ts
  for (const child of item.children) {
    if (child.status === 'running' || child.status === 'pending') complete(child, 'interrupted', ts)
  }
}

function group(parts: Part[], seq: number) {
  const last = parts.at(-1)
  if (last?.kind === 'group') return last.items
  const items: Activity[] = []
  parts.push({ kind: 'group', seq, items })
  return items
}

function activities(parts: Part[]) {
  return parts.flatMap(part => part.kind === 'group' ? part.items : [])
}

function start(items: Activity[], ev: ChatEvent) {
  const p = ev.payload
  const args = object(p.arguments)
  const manual = ev.type === 'skill_start'
  const tool = String(p.name ?? '')
  const skill = manual || tool === 'load_skill'
  const agent = !manual && (tool === 'spawn_agent' || tool === 'send_message')
  const name = skill ? String(manual ? p.name : args.name ?? '未知技能')
    : agent ? String(args.role ?? (tool === 'send_message' ? '追加任务' : 'general-purpose')) : tool
  items.push({
    seq: ev.seq, kind: skill ? 'skill' : agent ? 'agent' : 'tool', name, args,
    start: ev.ts, output: '', children: [],
    operationId: typeof p.operation_id === 'string' ? p.operation_id : undefined,
    status: p.operation_id && !ev.type.startsWith('subagent_') ? 'pending' : 'running',
    description: String(p.description ?? ''), version: p.version ? String(p.version) : undefined,
    callId: manual ? 'manual' : String(p.call_id),
  })
}

function result(items: Activity[], ev: ChatEvent) {
  const p = ev.payload
  const manual = ev.type === 'skill_end'
  const callId = manual ? 'manual' : String(p.call_id)
  const output = String(p.output ?? p.message ?? '')
  const item = items.find(a => a.callId === callId && (a.status === 'running' || a.status === 'pending'))
  if (p.status === 'interrupted' || p.status === 'skipped') {
    if (item) {
      item.output = p.status === 'skipped' ? '收到补充指令，本次调用未执行。' : output
      complete(item, p.status, ev.ts)
    }
    return
  }
  if (!manual && (p.name === 'wait_agent' || p.name === 'interrupt_agent')) {
    const data = object(output)
    const target = items.slice().reverse().find(a => a.kind === 'agent' && a.agentId && a.agentId === data.agent_id)
    if (target) {
      if (data.message) target.error = String(data.message)
      if (!target.output) target.output = String(data.answer ?? '')
      complete(target, resultStatus(data.status), ev.ts)
    }
    return
  }
  if (!item) return
  if (item.kind === 'agent') {
    const data = object(output)
    if (data.status === 'started' && data.agent_id) {
      item.agentId = String(data.agent_id)
      item.runId = data.run_id ? String(data.run_id) : undefined
      item.name = String(data.role ?? item.name)
      item.mode = String(data.mode ?? item.args.mode ?? 'spawn')
      return
    }
    item.error = String(data.message ?? output)
    complete(item, 'error', ev.ts)
    return
  }
  item.output = output
  const failed = p.failed ?? /^(工具执行出错|未知工具|权限拒绝|未找到该技能|请读完本批)/.test(output)
  complete(item, failed ? 'error' : 'completed', ev.ts)
}

// 历史重放和实时推送走同一条投影路径。工具编号只在各自的子任务中配对。
export function foldPart(parts: Part[], ev: ChatEvent) {
  const p = ev.payload
  if (ev.type === 'operation_start') {
    const item = activities(parts).find(a => a.operationId === p.operation_id && a.status === 'pending')
    if (item) {
      item.status = 'running'
      item.start = ev.ts
    }
  } else if (ev.type === 'user_steer') {
    const prefix = p.skill && !p.skill_command ? '/' + p.skill + ' ' : ''
    parts.push({ kind: 'steer', seq: ev.seq, text: prefix + String(p.content ?? '') })
  } else if (ev.type === 'text_delta') {
    const last = parts.at(-1)
    const text = String(p.content ?? '')
    if (last?.kind === 'text') last.text += text
    else parts.push({ kind: 'text', seq: ev.seq, text })
  } else if (ev.type === 'tool_call' || ev.type === 'skill_start') {
    if (ev.type === 'tool_call' && (p.name === 'wait_agent' || p.name === 'interrupt_agent')) return
    start(group(parts, ev.seq), ev)
  } else if (ev.type === 'tool_result' || ev.type === 'skill_end') {
    result(activities(parts), ev)
  } else if (ev.type.startsWith('subagent_')) {
    const target = activities(parts).find(a => a.kind === 'agent' && a.runId === p.run_id && a.agentId === p.agent_id)
    if (!target) return
    switch (ev.type) {
      case 'subagent_start':
        target.temporary = Boolean(p.temporary)
        target.version = String(p.version ?? '')
        break
      case 'subagent_tool_call': start(target.children, ev); break
      case 'subagent_tool_result': result(target.children, ev); break
      case 'subagent_text_delta': target.output += String(p.content ?? ''); break
      case 'subagent_end':
        if (p.message) target.error = String(p.message)
        complete(target, resultStatus(p.status), ev.ts)
        break
    }
  }
}

export function finishParts(parts: Part[], ts: number, failed = false) {
  for (const item of activities(parts)) {
    if (item.status === 'running' || item.status === 'pending') complete(item, failed ? 'error' : 'interrupted', ts)
  }
}
